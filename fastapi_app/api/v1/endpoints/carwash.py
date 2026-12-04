"""Bami-Wash — car wash business line. Modeled on estates.py (own tables, own
authz, own endpoint file — there is no generic "business line" concept on this
platform, see core/authz.py's module docstring). Customer payments reuse the
platform's existing Wallet/Transaction ledger (see wallet.py, meters.py's
topup_my_meter for the debit pattern this file's QR-scan mirrors) rather than
a separate wallet system — top-ups happen through the existing bank-deposits
flow in misc.py, nothing new needed there."""
import io
import json
import logging
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Optional

import cloudinary, cloudinary.uploader
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form
from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from pydantic import BaseModel, ConfigDict, Field
from middleware.camelize import _snake_to_camel
from jose import JWTError, jwt

from models.carwash import (
    CarWashStation, CarWashVehicle, CarWashService, CarWashAddon,
    CarWashOrder, CarWashOrderItem, CarWashStatusEvent, CarWashQrPayment,
    CarWashSupportTicket, CarWashRecord, ChargeTicket,
)
from models.activity import StationActivity
from models.user import User
from models.wallet import Wallet
from models.transaction import Transaction
from models.notification import Notification
from core.security import get_current_user, hash_password
from core.database import get_db
from core.authz import (
    STATION_ROLES, station_role, has_station_role, require_station_role,
    require_station_access, accessible_station_ids,
)
from core.contact_unique import real_email, phone_key
from core.db_helpers import find_one, find_all, save, count, sum_col
from core.contact_unique import ensure_unique_contact
from core.config import settings
from models.base import gen_uuid
from utils.tenant_helpers import generate_temp_password
from utils.email_service import send_welcome_email
from utils.onboarding import login_identity, deliver_credentials
from utils.time_utils import utcnow
from utils import sms_service
from services import llm
from utils import activity

router = APIRouter(prefix="/carwash", tags=["Car Wash"])
logger = logging.getLogger("bamihost")
ADMIN_ROLES = {"super_admin", "admin", "super_manager", "business_owner"}

_QR_TYP = "carwash_qr"
VEHICLE_TYPES = ("saloon", "suv", "pickup", "bus", "truck", "tricycle", "motorcycle")
_FORWARD_TRANSITIONS = {
    "scheduled": {"queued", "cancelled"},
    "queued": {"in_wash", "cancelled"},
    "in_wash": {"drying", "cancelled"},
    "drying": {"ready", "cancelled"},
    "ready": {"completed"},
}


class _Body(BaseModel):
    """Request bodies accept both base_price and basePrice (the website sends camelCase)."""
    model_config = ConfigDict(alias_generator=_snake_to_camel, populate_by_name=True)


# ── serializers ────────────────────────────────────────────────────────────────

def _station(s: CarWashStation, user: Optional[User] = None) -> dict:
    return {
        "id": s.id, "name": s.name, "slug": s.slug, "description": s.description,
        "address": s.address, "owner": s.owner, "members": s.members or [],
        "opens_at": s.opens_at, "closes_at": s.closes_at,
        "kind": s.kind, "settings": s.settings or {},
        "is_active": s.is_active, "created_at": s.created_at, "updated_at": s.updated_at,
        "my_role": station_role(s, user) if user is not None else None,
    }


def _vehicle(v: CarWashVehicle) -> dict:
    return {
        "id": v.id, "user_id": v.user_id, "make": v.make, "model": v.model,
        "year": v.year, "color": v.color, "plate": v.plate, "is_default": v.is_default,
        "is_active": v.is_active, "created_at": v.created_at, "updated_at": v.updated_at,
    }


def _service(sv: CarWashService) -> dict:
    return {
        "id": sv.id, "station_id": sv.station_id, "name": sv.name,
        "description": sv.description, "base_price": sv.base_price,
        # A list, not a map: the JSON key conversion must not rename car types.
        "type_prices": [{"type": t, "price": p} for t, p in (sv.type_prices or {}).items()],
        "duration_min": sv.duration_min, "kind": sv.kind, "is_active": sv.is_active,
        "created_at": sv.created_at, "updated_at": sv.updated_at,
    }


def _addon(a: CarWashAddon) -> dict:
    return {
        "id": a.id, "station_id": a.station_id, "service_id": a.service_id,
        "name": a.name, "price": a.price, "is_active": a.is_active,
        "created_at": a.created_at, "updated_at": a.updated_at,
    }


def _order(o: CarWashOrder) -> dict:
    return {
        "id": o.id, "ref": o.ref, "station_id": o.station_id, "user_id": o.user_id,
        "vehicle_id": o.vehicle_id, "service_id": o.service_id, "status": o.status,
        "total": o.total, "scheduled_at": o.scheduled_at, "queued_at": o.queued_at,
        "slot_start": o.slot_start, "paid_at": o.paid_at, "staff_id": o.staff_id,
        "cancelled_reason": o.cancelled_reason,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def _status_event(e: CarWashStatusEvent) -> dict:
    return {"id": e.id, "order_id": e.order_id, "status": e.status,
            "note": e.note, "actor_id": e.actor_id, "at": e.at}


def _order_item(i: CarWashOrderItem) -> dict:
    return {"id": i.id, "order_id": i.order_id, "addon_id": i.addon_id,
            "name": i.name, "price": i.price, "created_at": i.created_at}


def _qr(q: CarWashQrPayment) -> dict:
    return {
        "id": q.id, "order_id": q.order_id, "amount": q.amount,
        "expires_at": q.expires_at, "status": q.status,
        "staff_id": q.staff_id, "paid_at": q.paid_at, "created_at": q.created_at,
    }


def _ticket(t: CarWashSupportTicket) -> dict:
    return {
        "id": t.id, "station_id": t.station_id, "user_id": t.user_id,
        "order_id": t.order_id, "subject": t.subject, "description": t.description,
        "status": t.status, "resolution_note": t.resolution_note,
        "refund_amount": t.refund_amount, "refund_transaction_id": t.refund_transaction_id,
        "resolved_by": t.resolved_by, "resolved_at": t.resolved_at,
        "created_at": t.created_at, "updated_at": t.updated_at,
    }


async def _accessible_station_ids(db: AsyncSession, user: User) -> list[str]:
    ids = await accessible_station_ids(db, user)
    if ids is None:
        result = await db.execute(select(CarWashStation.id).where(CarWashStation.is_active == True))
        return [r[0] for r in result.all()]
    return list(ids)


async def _station_revenue(db: AsyncSession, station_ids: list[str], since: datetime):
    result = await db.execute(
        select(func.coalesce(func.sum(CarWashQrPayment.amount), 0))
        .join(CarWashOrder, CarWashOrder.id == CarWashQrPayment.order_id)
        .where(CarWashOrder.station_id.in_(station_ids),
               CarWashQrPayment.status == "paid", CarWashQrPayment.paid_at >= since)
    )
    return result.scalar() or 0


async def _get_station_or_404(db: AsyncSession, station_id: str) -> CarWashStation:
    station = await find_one(db, CarWashStation, CarWashStation.id == station_id, CarWashStation.is_active == True)
    if not station:
        raise HTTPException(status_code=404, detail="Station not found")
    return station


async def _get_order_or_404(db: AsyncSession, order_id: str) -> CarWashOrder:
    order = await find_one(db, CarWashOrder, CarWashOrder.id == order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


# ── stations: overview + CRUD ───────────────────────────────────────────────────

@router.get("/overview/all")
async def get_carwash_overview_all(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Feeds the cross-business portfolio card — real numbers, not mock data."""
    ids = await _accessible_station_ids(db, user)
    if not ids:
        return {"success": True, "data": {
            "stations": 0, "orders_today": 0, "revenue_30d": 0, "open_tickets": 0,
        }}
    now = utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    thirty_ago = now - timedelta(days=30)

    orders_today = await count(db, CarWashOrder, CarWashOrder.station_id.in_(ids),
                               CarWashOrder.created_at >= today_start)
    revenue_30d = await _station_revenue(db, ids, thirty_ago)
    open_tickets = await count(db, CarWashSupportTicket, CarWashSupportTicket.station_id.in_(ids),
                               CarWashSupportTicket.status == "open")

    return {"success": True, "data": {
        "stations": len(ids), "orders_today": orders_today,
        "revenue_30d": revenue_30d or 0, "open_tickets": open_tickets,
    }}


@router.get("/stations")
async def list_stations(
    kind: str = Query("car_wash"),   # car_wash | charging | all (older apps send nothing)
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ids = await _accessible_station_ids(db, user)
    if not ids:
        return {"success": True, "count": 0, "data": []}
    kinds = ("car_wash", "charging") if kind == "all" else (kind,)
    items = await find_all(db, CarWashStation, CarWashStation.id.in_(ids), CarWashStation.is_active == True,
                           CarWashStation.kind.in_(kinds), order_by=CarWashStation.created_at.desc())
    return {"success": True, "count": len(items), "data": [_station(s, user) for s in items]}


class StationCreate(_Body):
    name: str
    kind: str = Field("car_wash", pattern="^(car_wash|charging)$")
    description: Optional[str] = None
    address: Optional[str] = None
    opens_at: Optional[str] = None
    closes_at: Optional[str] = None


class StationUpdate(_Body):
    name: Optional[str] = None
    description: Optional[str] = None
    address: Optional[str] = None
    opens_at: Optional[str] = None
    closes_at: Optional[str] = None


@router.post("/stations", status_code=201)
async def create_station(
    body: StationCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role not in {"super_admin", "business_owner"}:
        raise HTTPException(status_code=403, detail="Not authorized to create a station")
    station = CarWashStation(id=gen_uuid(), **body.model_dump(exclude_none=True),
                             owner=user.id, created_by=user.id)
    await save(db, station)
    return {"success": True, "data": _station(station, user)}


@router.get("/stations/{station_id}")
async def get_station(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    return {"success": True, "data": _station(station, user)}


@router.put("/stations/{station_id}")
async def update_station(
    station_id: str,
    body: StationUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(station, k, v)
    station.updated_by = user.id
    station.updated_at = utcnow()
    await save(db, station)
    return {"success": True, "data": _station(station, user)}


@router.delete("/stations/{station_id}")
async def delete_station(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    station.is_active = False
    station.updated_by = user.id
    station.updated_at = utcnow()
    await save(db, station)
    return {"success": True, "message": "Station deleted"}


@router.get("/stations/{station_id}/overview")
async def get_station_overview(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")

    now = utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    thirty_ago = now - timedelta(days=30)

    queue_len = await count(db, CarWashOrder, CarWashOrder.station_id == station_id,
                            CarWashOrder.status.in_(("queued", "in_wash", "drying")))
    orders_today = await count(db, CarWashOrder, CarWashOrder.station_id == station_id,
                               CarWashOrder.created_at >= today_start)
    completed_today = await count(db, CarWashOrder, CarWashOrder.station_id == station_id,
                                  CarWashOrder.status == "completed", CarWashOrder.updated_at >= today_start)
    revenue_today = await _station_revenue(db, [station_id], today_start)
    revenue_30d = await _station_revenue(db, [station_id], thirty_ago)
    open_tickets = await count(db, CarWashSupportTicket, CarWashSupportTicket.station_id == station_id,
                               CarWashSupportTicket.status == "open")

    return {"success": True, "data": {
        "station": {"id": station.id, "name": station.name},
        "queue_length": queue_len,
        "orders_today": orders_today,
        "completed_today": completed_today,
        "revenue_today": revenue_today or 0,
        "revenue_30d": revenue_30d or 0,
        "open_tickets": open_tickets,
    }}


# ── station staff ────────────────────────────────────────────────────────────

class StaffAssign(_Body):
    name: str
    email: Optional[str] = None
    role: str = "staff"   # staff | admin
    phone: Optional[str] = None
    sendCredentials: bool = True


class StaffUpdate(_Body):
    role: str


def _may_reset(station: CarWashStation, actor: User, target: User) -> bool:
    """Who may set a new password for a worker: only the station admin, only for
    a car-wash worker account, and only one that admin created (or the platform
    admin). Anything wider would let an owner take over someone else's account."""
    return (station_role(station, actor) == "admin" and target.role == "wash_staff"
            and (actor.role == "super_admin" or target.created_by == actor.id))


@router.get("/stations/{station_id}/staff")
async def list_station_staff(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    owner = await db.get(User, station.owner) if station.owner else None
    out = []
    for m in (station.members or []):
        if not isinstance(m, dict):
            continue
        u = await db.get(User, m.get("user_id")) if m.get("user_id") else None
        out.append({
            "userId": m.get("user_id"), "email": (real_email(u.email if u else m.get("email")) or ""),
            "phone": (u.phone if u else None),
            "canResetPassword": bool(u) and _may_reset(station, user, u),
            "name": (u.name if u else None), "role": m.get("role"),
            "isActive": (u.is_active if u else None),
        })
    return {
        "success": True,
        "owner": ({"userId": owner.id, "email": real_email(owner.email) or "", "phone": owner.phone, "name": owner.name, "role": "admin"} if owner else None),
        "members": out,
    }


@router.post("/stations/{station_id}/staff", status_code=201)
async def add_station_staff(
    station_id: str,
    body: StaffAssign,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    """Mirrors add_estate_member in estates.py, scoped to a station. Gated to
    the station's own admin (owner) or a platform admin — deliberately looser
    than Estate's require_super_admin-only gate, since this is a single-owner
    business and routing every staff hire through platform support has no
    upside here."""
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, actor, station_id, "admin")

    role = (body.role or "").strip().lower()
    if role not in STATION_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {', '.join(STATION_ROLES)}")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name and phone number are required")
    email, real_mail, phone = login_identity(body.email, body.phone)
    if station.owner and (owner := await db.get(User, station.owner)) and owner.email.lower() == email:
        raise HTTPException(status_code=409, detail="This person is already the station owner (admin)")

    user = await find_one(db, User, func.lower(User.email) == email)
    if not user:
        # Someone who already has an account (e.g. staff at another of your businesses)
        # is recognised by their phone number, so one person can work in several.
        key = phone_key(phone)
        same = [u for u in (await db.execute(select(User).where(
            User.is_active == True, User.phone.like(f"%{key[-4:]}%")))).scalars() if phone_key(u.phone) == key]
        if len(same) > 1:
            raise HTTPException(status_code=409, detail="More than one account uses this number. Add them by their email.")
        user = same[0] if same else None
    if user and station.owner == user.id:
        raise HTTPException(status_code=409, detail="This person is already the station owner (admin)")
    await ensure_unique_contact(db, phone=phone, exclude_user_ids=[user.id if user else None])
    created = False
    password = None
    if not user:
        password = generate_temp_password(6)
        user = User(id=gen_uuid(), name=name, email=email, phone=phone,
                    password=hash_password(password), role="wash_staff",
                    created_by=actor.id, email_verified=True)
        await save(db, user)
        created = True
    # An existing account keeps its password: adding someone to a station must
    # never give the person adding them a way into that account.

    members = [m for m in (station.members or [])
               if not (isinstance(m, dict) and m.get("user_id") == user.id)]
    members.append({"user_id": user.id, "email": user.email, "role": role})
    station.members = members
    station.updated_by = actor.id
    station.updated_at = utcnow()
    await save(db, station)

    await activity.record(db, station_id, actor, "staff_added", f"Added {user.name} to the team", user.id)
    credentials_sent = False
    cred = {}
    if body.sendCredentials and password:
        cred = await deliver_credentials(user.name, real_mail, user.phone or phone, password)
        credentials_sent = bool(cred.get("channels"))

    return {"success": True, "message": "Staff assigned",
            "data": {"userId": user.id, "email": real_mail or "", "name": user.name,
                     "phone": user.phone or phone,
                     "role": role, "accountCreated": created, "credentialsSent": credentials_sent,
                     "login": cred.get("login"),
                     # Shown to the admin who just created the account, so they can
                     # pass it on if the text message fails. Never for existing accounts.
                     "tempPassword": password if created else None}}


@router.post("/stations/{station_id}/staff/{user_id}/reset-password")
async def reset_station_staff_password(
    station_id: str,
    user_id: str,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    """A new temporary password for a worker, for the admin to pass on."""
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, actor, station_id, "admin")
    if not any(isinstance(m, dict) and m.get("user_id") == user_id for m in (station.members or [])):
        raise HTTPException(status_code=404, detail="Staff member not found on this station")
    worker = await db.get(User, user_id)
    if not worker or not worker.is_active or not _may_reset(station, actor, worker):
        raise HTTPException(status_code=403, detail="You can't reset this person's password. "
                                                    "They can use 'Forgot password' to get a code.")
    password = generate_temp_password(6)
    worker.password = hash_password(password)
    await save(db, worker)
    await activity.record(db, station_id, actor, "password_reset", f"New password created for {worker.name}", worker.id)
    cred = await deliver_credentials(worker.name, real_email(worker.email), worker.phone, password)
    return {"success": True, "message": "New password created",
            "data": {"userId": worker.id, "name": worker.name, "phone": worker.phone,
                     "email": real_email(worker.email) or "", "tempPassword": password,
                     "credentialsSent": bool(cred.get("channels"))}}


@router.put("/stations/{station_id}/staff/{user_id}")
async def update_station_staff(
    station_id: str,
    user_id: str,
    body: StaffUpdate,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, actor, station_id, "admin")
    role = (body.role or "").strip().lower()
    if role not in STATION_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {', '.join(STATION_ROLES)}")
    found = False
    new_members = []
    for m in (station.members or []):
        if isinstance(m, dict) and m.get("user_id") == user_id:
            new_members.append({**m, "role": role})
            found = True
        else:
            new_members.append(m)
    if not found:
        raise HTTPException(status_code=404, detail="Staff member not found on this station")
    station.members = new_members
    station.updated_by = actor.id
    station.updated_at = utcnow()
    await save(db, station)
    return {"success": True, "message": "Staff role updated"}


@router.delete("/stations/{station_id}/staff/{user_id}")
async def remove_station_staff(
    station_id: str,
    user_id: str,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, actor, station_id, "admin")
    station.members = [m for m in (station.members or [])
                       if not (isinstance(m, dict) and m.get("user_id") == user_id)]
    station.updated_by = actor.id
    station.updated_at = utcnow()
    await save(db, station)
    return {"success": True, "message": "Staff removed"}


# ── services & addons ────────────────────────────────────────────────────────

def _check_type_prices(prices: Optional[dict]) -> Optional[dict]:
    if prices is None:
        return None
    if any(t not in VEHICLE_TYPES or not 0 <= p <= 10_000_000 for t, p in prices.items()):
        raise HTTPException(status_code=400, detail="Check the car type prices")
    return prices


def _price_for(service: CarWashService, vehicle_type: Optional[str]) -> float:
    return (service.type_prices or {}).get(vehicle_type or "", service.base_price)


class ServiceCreate(_Body):
    name: str
    description: Optional[str] = None
    base_price: float = Field(ge=0, allow_inf_nan=False)
    duration_min: int = 30
    kind: str = "queue"   # queue | slot
    type_prices: Optional[dict[str, float]] = None


class ServiceUpdate(_Body):
    name: Optional[str] = None
    description: Optional[str] = None
    base_price: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    duration_min: Optional[int] = None
    kind: Optional[str] = None
    type_prices: Optional[dict[str, float]] = None


@router.get("/stations/{station_id}/services")
async def list_station_services(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Any authenticated user may browse — customers need this to book."""
    await _get_station_or_404(db, station_id)
    items = await find_all(db, CarWashService, CarWashService.station_id == station_id,
                           CarWashService.is_active == True, order_by=CarWashService.name.asc())
    return {"success": True, "count": len(items), "data": [_service(s) for s in items]}


@router.post("/stations/{station_id}/services", status_code=201)
async def create_station_service(
    station_id: str,
    body: ServiceCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    if body.kind not in ("queue", "slot"):
        raise HTTPException(status_code=400, detail="kind must be 'queue' or 'slot'")
    _check_type_prices(body.type_prices)
    service = CarWashService(id=gen_uuid(), station_id=station_id, **body.model_dump())
    await save(db, service)
    await activity.record(db, station_id, user, "price_set", f"Added service {service.name} at N{service.base_price:,.0f}", service.id)
    return {"success": True, "data": _service(service)}


@router.put("/services/{service_id}")
async def update_service(
    service_id: str,
    body: ServiceUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    service = await find_one(db, CarWashService, CarWashService.id == service_id, CarWashService.is_active == True)
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")
    await require_station_access(db, user, service.station_id, "admin")
    _check_type_prices(body.type_prices)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(service, k, v)
    service.updated_at = utcnow()
    await save(db, service)
    await activity.record(db, service.station_id, user, "price_set", f"Changed service {service.name}: N{service.base_price:,.0f}", service.id)
    return {"success": True, "data": _service(service)}


@router.delete("/services/{service_id}")
async def delete_service(
    service_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    service = await find_one(db, CarWashService, CarWashService.id == service_id, CarWashService.is_active == True)
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")
    await require_station_access(db, user, service.station_id, "admin")
    service.is_active = False
    service.updated_at = utcnow()
    await save(db, service)
    return {"success": True, "message": "Service deleted"}


class AddonCreate(_Body):
    service_id: Optional[str] = None
    name: str
    price: float = Field(ge=0, allow_inf_nan=False)


class AddonUpdate(_Body):
    name: Optional[str] = None
    price: Optional[float] = Field(None, ge=0, allow_inf_nan=False)


@router.get("/stations/{station_id}/addons")
async def list_station_addons(
    station_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, station_id)
    items = await find_all(db, CarWashAddon, CarWashAddon.station_id == station_id,
                           CarWashAddon.is_active == True, order_by=CarWashAddon.name.asc())
    return {"success": True, "count": len(items), "data": [_addon(a) for a in items]}


@router.post("/stations/{station_id}/addons", status_code=201)
async def create_station_addon(
    station_id: str,
    body: AddonCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    addon = CarWashAddon(id=gen_uuid(), station_id=station_id, **body.model_dump())
    await save(db, addon)
    return {"success": True, "data": _addon(addon)}


@router.put("/addons/{addon_id}")
async def update_addon(
    addon_id: str,
    body: AddonUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    addon = await find_one(db, CarWashAddon, CarWashAddon.id == addon_id, CarWashAddon.is_active == True)
    if not addon:
        raise HTTPException(status_code=404, detail="Add-on not found")
    await require_station_access(db, user, addon.station_id, "admin")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(addon, k, v)
    addon.updated_at = utcnow()
    await save(db, addon)
    return {"success": True, "data": _addon(addon)}


@router.delete("/addons/{addon_id}")
async def delete_addon(
    addon_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    addon = await find_one(db, CarWashAddon, CarWashAddon.id == addon_id, CarWashAddon.is_active == True)
    if not addon:
        raise HTTPException(status_code=404, detail="Add-on not found")
    await require_station_access(db, user, addon.station_id, "admin")
    addon.is_active = False
    addon.updated_at = utcnow()
    await save(db, addon)
    return {"success": True, "message": "Add-on deleted"}


# ── vehicles (customer self-service) ─────────────────────────────────────────

class VehicleCreate(_Body):
    make: str
    model: str
    year: Optional[int] = None
    color: Optional[str] = None
    plate: str
    is_default: Optional[bool] = None


class VehicleUpdate(_Body):
    make: Optional[str] = None
    model: Optional[str] = None
    year: Optional[int] = None
    color: Optional[str] = None
    plate: Optional[str] = None
    is_default: Optional[bool] = None


async def _clear_other_defaults(db: AsyncSession, user_id: str, except_id: str) -> None:
    others = await find_all(db, CarWashVehicle, CarWashVehicle.user_id == user_id,
                            CarWashVehicle.is_active == True, CarWashVehicle.id != except_id,
                            CarWashVehicle.is_default == True)
    for v in others:
        v.is_default = False
        await save(db, v)


@router.get("/vehicles/my")
async def list_my_vehicles(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    items = await find_all(db, CarWashVehicle, CarWashVehicle.user_id == user.id,
                           CarWashVehicle.is_active == True, order_by=CarWashVehicle.created_at.desc())
    return {"success": True, "count": len(items), "data": [_vehicle(v) for v in items]}


@router.post("/vehicles", status_code=201)
async def create_vehicle(
    body: VehicleCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    existing_count = await count(db, CarWashVehicle, CarWashVehicle.user_id == user.id,
                                 CarWashVehicle.is_active == True)
    data = body.model_dump()
    is_default = data.pop("is_default", None)
    is_default = True if existing_count == 0 else bool(is_default)
    vehicle = CarWashVehicle(id=gen_uuid(), user_id=user.id, is_default=is_default, **data)
    await save(db, vehicle)
    if is_default:
        await _clear_other_defaults(db, user.id, vehicle.id)
    return {"success": True, "data": _vehicle(vehicle)}


async def _get_vehicle_or_404(db: AsyncSession, vehicle_id: str) -> CarWashVehicle:
    vehicle = await find_one(db, CarWashVehicle, CarWashVehicle.id == vehicle_id, CarWashVehicle.is_active == True)
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    return vehicle


@router.get("/vehicles/{vehicle_id}")
async def get_vehicle(
    vehicle_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    vehicle = await _get_vehicle_or_404(db, vehicle_id)
    if vehicle.user_id != user.id and user.role not in ADMIN_ROLES and user.role != "wash_staff":
        raise HTTPException(status_code=404, detail="Vehicle not found")
    return {"success": True, "data": _vehicle(vehicle)}


@router.put("/vehicles/{vehicle_id}")
async def update_vehicle(
    vehicle_id: str,
    body: VehicleUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    vehicle = await _get_vehicle_or_404(db, vehicle_id)
    if vehicle.user_id != user.id:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(vehicle, k, v)
    vehicle.updated_at = utcnow()
    await save(db, vehicle)
    if body.is_default:
        await _clear_other_defaults(db, user.id, vehicle.id)
    return {"success": True, "data": _vehicle(vehicle)}


@router.delete("/vehicles/{vehicle_id}")
async def delete_vehicle(
    vehicle_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    vehicle = await _get_vehicle_or_404(db, vehicle_id)
    if vehicle.user_id != user.id:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    vehicle.is_active = False
    vehicle.updated_at = utcnow()
    await save(db, vehicle)
    return {"success": True, "message": "Vehicle removed"}


# ── orders ────────────────────────────────────────────────────────────────────

class OrderCreate(_Body):
    station_id: str
    vehicle_id: str
    service_id: str
    addon_ids: list[str] = []
    scheduled_at: Optional[datetime] = None


@router.post("/orders", status_code=201)
async def create_order(
    body: OrderCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, body.station_id)
    vehicle = await _get_vehicle_or_404(db, body.vehicle_id)
    if vehicle.user_id != user.id:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    service = await find_one(db, CarWashService, CarWashService.id == body.service_id,
                             CarWashService.station_id == body.station_id, CarWashService.is_active == True)
    if not service:
        raise HTTPException(status_code=404, detail="Service not found at this station")

    addons = []
    if body.addon_ids:
        addons = await find_all(db, CarWashAddon, CarWashAddon.id.in_(body.addon_ids),
                                CarWashAddon.station_id == body.station_id, CarWashAddon.is_active == True)
        if len(addons) != len(set(body.addon_ids)):
            raise HTTPException(status_code=400, detail="One or more add-ons were not found at this station")

    total = service.base_price + sum(a.price for a in addons)
    now = utcnow()
    status = "scheduled" if body.scheduled_at else "queued"
    order_id = gen_uuid()
    order = CarWashOrder(
        id=order_id, ref=f"BW-{order_id[:8].upper()}", station_id=body.station_id, user_id=user.id,
        vehicle_id=body.vehicle_id, service_id=body.service_id, status=status,
        total=total, scheduled_at=body.scheduled_at,
        queued_at=(None if body.scheduled_at else now),
    )
    await save(db, order)

    for a in addons:
        await save(db, CarWashOrderItem(id=gen_uuid(), order_id=order.id, addon_id=a.id, name=a.name, price=a.price))

    await save(db, CarWashStatusEvent(id=gen_uuid(), order_id=order.id, status=status, actor_id=user.id))
    return {"success": True, "data": _order(order)}


@router.get("/orders/my")
async def list_my_orders(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = 1,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    conditions = [CarWashOrder.user_id == user.id]
    if status_filter:
        conditions.append(CarWashOrder.status == status_filter)
    skip = (page - 1) * limit
    total = await count(db, CarWashOrder, *conditions)
    items = await find_all(db, CarWashOrder, *conditions, order_by=CarWashOrder.created_at.desc(), skip=skip, limit=limit)
    return {"success": True, "count": len(items), "total": total, "data": [_order(o) for o in items]}


@router.get("/stations/{station_id}/orders")
async def list_station_orders(
    station_id: str,
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = 1,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Staff live-queue view. `status` accepts a comma-separated list."""
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    conditions = [CarWashOrder.station_id == station_id]
    if status_filter:
        statuses = [s.strip() for s in status_filter.split(",") if s.strip()]
        if statuses:
            conditions.append(CarWashOrder.status.in_(statuses))
    skip = (page - 1) * limit
    total = await count(db, CarWashOrder, *conditions)
    items = await find_all(db, CarWashOrder, *conditions, order_by=CarWashOrder.created_at.asc(), skip=skip, limit=limit)

    # Denormalized display fields for the staff queue screen (mobile + web) —
    # small enough scale for a single station that per-row lookups are fine.
    data = []
    for o in items:
        customer = await db.get(User, o.user_id)
        vehicle = await db.get(CarWashVehicle, o.vehicle_id)
        service = await db.get(CarWashService, o.service_id)
        data.append({
            **_order(o),
            "customer_name": customer.name if customer else None,
            "vehicle_label": f"{vehicle.make} {vehicle.model} · {vehicle.plate}" if vehicle else None,
            "service_name": service.name if service else None,
        })
    return {"success": True, "count": len(items), "total": total, "data": data}


async def _require_order_access(db: AsyncSession, user: User, order: CarWashOrder, min_role: str = "staff"):
    if order.user_id == user.id:
        return
    await require_station_access(db, user, order.station_id, min_role)


@router.get("/orders/{order_id}")
async def get_order(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = await _get_order_or_404(db, order_id)
    await _require_order_access(db, user, order)
    events = await find_all(db, CarWashStatusEvent, CarWashStatusEvent.order_id == order_id,
                            order_by=CarWashStatusEvent.at.asc())
    items = await find_all(db, CarWashOrderItem, CarWashOrderItem.order_id == order_id)
    return {"success": True, "data": {**_order(order), "timeline": [_status_event(e) for e in events],
                                      "items": [_order_item(i) for i in items]}}


class OrderStatusUpdate(_Body):
    status: str
    note: Optional[str] = None


@router.patch("/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    body: OrderStatusUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = await _get_order_or_404(db, order_id)
    await require_station_access(db, user, order.station_id, "staff")

    new_status = (body.status or "").strip().lower()
    allowed = _FORWARD_TRANSITIONS.get(order.status, set())
    if new_status not in allowed:
        raise HTTPException(status_code=400,
                            detail=f"Cannot move from '{order.status}' to '{new_status}'")

    order.status = new_status
    order.staff_id = user.id
    if new_status == "queued" and not order.queued_at:
        order.queued_at = utcnow()
    order.updated_at = utcnow()
    await save(db, order)
    await save(db, CarWashStatusEvent(id=gen_uuid(), order_id=order.id, status=new_status,
                                      note=body.note, actor_id=user.id))

    if new_status == "ready":
        customer = await db.get(User, order.user_id)
        message = "Your car is ready for pickup at Bami-Wash!"
        await save(db, Notification(id=gen_uuid(), user=order.user_id,
                                    title="Car Ready", message=message, type="car_wash_ready"))
        if customer and customer.phone and sms_service.is_configured():
            try:
                await sms_service.send_sms(customer.phone, message)
            except Exception:
                pass

    return {"success": True, "data": _order(order)}


class OrderCancel(_Body):
    reason: Optional[str] = None


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: str,
    body: OrderCancel,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = await _get_order_or_404(db, order_id)
    is_customer = order.user_id == user.id
    if not is_customer:
        await require_station_access(db, user, order.station_id, "staff")
    if order.status not in _FORWARD_TRANSITIONS or "cancelled" not in _FORWARD_TRANSITIONS.get(order.status, set()):
        raise HTTPException(status_code=400, detail=f"Cannot cancel an order that is '{order.status}'")
    if is_customer and order.status not in ("scheduled", "queued"):
        raise HTTPException(status_code=400, detail="Contact the station to cancel an order already in progress")

    order.status = "cancelled"
    order.cancelled_reason = body.reason
    order.updated_at = utcnow()
    await save(db, order)
    await save(db, CarWashStatusEvent(id=gen_uuid(), order_id=order.id, status="cancelled",
                                      note=body.reason, actor_id=user.id))
    return {"success": True, "data": _order(order)}


# ── QR payment (the debit core) ──────────────────────────────────────────────

@router.post("/orders/{order_id}/qr/issue", status_code=201)
async def issue_order_qr(
    order_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = await _get_order_or_404(db, order_id)
    await require_station_access(db, user, order.station_id, "staff")
    if order.status not in ("scheduled", "queued"):
        raise HTTPException(status_code=400, detail="QR can only be issued before the wash starts")

    # Void any prior issued QR for this order — only one live QR at a time.
    prior = await find_all(db, CarWashQrPayment, CarWashQrPayment.order_id == order_id,
                           CarWashQrPayment.status == "issued")
    for p in prior:
        p.status = "void"
        await save(db, p)

    nonce = uuid.uuid4().hex
    expires_at = utcnow() + timedelta(minutes=10)
    qr = CarWashQrPayment(id=gen_uuid(), order_id=order_id, nonce=nonce, amount=order.total,
                          expires_at=expires_at, status="issued", staff_id=user.id)
    await save(db, qr)

    # order ref + staff name are embedded so the customer's app can show
    # "Pay ₦X to Bami-Wash" straight off the decoded token, no extra round trip.
    token = jwt.encode(
        {"typ": _QR_TYP, "order_id": order_id, "order_ref": order.ref, "qr_id": qr.id,
         "amount": order.total, "staff_name": user.name, "jti": nonce, "exp": expires_at},
        settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM,
    )
    return {"success": True, "data": {"qrToken": token, "qrId": qr.id, "amount": order.total,
                                      "expiresAt": expires_at}}


@router.get("/qr/{qr_id}")
async def get_qr_status(
    qr_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    qr = await find_one(db, CarWashQrPayment, CarWashQrPayment.id == qr_id)
    if not qr:
        raise HTTPException(status_code=404, detail="QR payment not found")
    order = await _get_order_or_404(db, qr.order_id)
    await _require_order_access(db, user, order)
    return {"success": True, "data": _qr(qr)}


class QrScan(_Body):
    qrToken: str


@router.post("/qr/scan")
async def scan_qr(
    body: QrScan,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Customer confirm+debit. Mirrors meters.py's topup_my_meter debit pattern.
    Race-condition note: no row-locking (matches the rest of this codebase's
    wallet-debit code — meters.py, wallet.py transfer/deduct do the same); two
    cheap guards close the realistic risk instead: a fresh status re-check here,
    and a deterministic Transaction.reference used as an idempotency key. True
    concurrent-request TOCTOU is a pre-existing platform-wide gap, not fixed here."""
    try:
        payload = jwt.decode(body.qrToken, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired QR code")
    if payload.get("typ") != _QR_TYP:
        raise HTTPException(status_code=400, detail="Invalid QR code")

    qr = await find_one(db, CarWashQrPayment, CarWashQrPayment.id == payload.get("qr_id"))
    if not qr:
        raise HTTPException(status_code=404, detail="QR payment not found")
    if qr.expires_at < utcnow():
        if qr.status == "issued":
            qr.status = "expired"
            await save(db, qr)
        raise HTTPException(status_code=400, detail="This QR code has expired")
    if qr.status != "issued":
        raise HTTPException(status_code=400, detail=f"This QR code is already {qr.status}")

    order = await _get_order_or_404(db, qr.order_id)
    if order.user_id != user.id:
        raise HTTPException(status_code=403, detail="This order does not belong to you")

    reference = f"CARWASH-QR-{qr.id}"
    existing_tx = await find_one(db, Transaction, Transaction.reference == reference,
                                 Transaction.type == "car_wash_payment")
    if existing_tx:
        # Already processed (double-tap) — return the prior result, don't double-debit.
        wallet = await find_one(db, Wallet, Wallet.user_id == user.id)
        return {"success": True, "message": "Already paid",
                "data": {"amountPaid": existing_tx.amount,
                         "newWalletBalance": wallet.balance if wallet else None,
                         "transactionId": existing_tx.id}}

    if qr.amount <= 0:
        raise HTTPException(status_code=400, detail="This order has nothing to pay")
    wallet = await find_one(db, Wallet, Wallet.user_id == user.id)
    if not wallet or wallet.balance < qr.amount:
        raise HTTPException(status_code=400, detail="Insufficient wallet balance")

    wallet.balance -= qr.amount
    wallet.total_spent += qr.amount
    wallet.updated_at = utcnow()
    await save(db, wallet)

    tx = Transaction(
        id=gen_uuid(), user=user.id, wallet_id=wallet.id, amount=qr.amount,
        type="car_wash_payment", status="completed", method="wallet", reference=reference,
        description=f"Bami-Wash payment — order {order.id[:8]}", created_by=user.id,
    )
    await save(db, tx)

    qr.status = "paid"
    qr.paid_at = utcnow()
    await save(db, qr)

    order.paid_at = qr.paid_at
    order.updated_at = utcnow()
    await save(db, order)

    return {"success": True, "message": "Payment successful",
            "data": {"amountPaid": qr.amount, "newWalletBalance": wallet.balance, "transactionId": tx.id}}


# ── support tickets ───────────────────────────────────────────────────────────

class TicketCreate(_Body):
    station_id: str
    order_id: Optional[str] = None
    subject: str
    description: str


@router.post("/support-tickets", status_code=201)
async def create_support_ticket(
    body: TicketCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, body.station_id)
    if body.order_id:
        order = await _get_order_or_404(db, body.order_id)
        if order.user_id != user.id or order.station_id != body.station_id:
            raise HTTPException(status_code=404, detail="Order not found")
    ticket = CarWashSupportTicket(id=gen_uuid(), user_id=user.id, **body.model_dump())
    await save(db, ticket)
    return {"success": True, "data": _ticket(ticket)}


@router.get("/support-tickets/my")
async def list_my_tickets(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    items = await find_all(db, CarWashSupportTicket, CarWashSupportTicket.user_id == user.id,
                           order_by=CarWashSupportTicket.created_at.desc())
    return {"success": True, "count": len(items), "data": [_ticket(t) for t in items]}


@router.get("/stations/{station_id}/support-tickets")
async def list_station_tickets(
    station_id: str,
    status_filter: Optional[str] = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    conditions = [CarWashSupportTicket.station_id == station_id]
    if status_filter:
        conditions.append(CarWashSupportTicket.status == status_filter)
    items = await find_all(db, CarWashSupportTicket, *conditions, order_by=CarWashSupportTicket.created_at.desc())
    return {"success": True, "count": len(items), "data": [_ticket(t) for t in items]}


@router.get("/support-tickets/{ticket_id}")
async def get_ticket(
    ticket_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ticket = await find_one(db, CarWashSupportTicket, CarWashSupportTicket.id == ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    if ticket.user_id != user.id:
        await require_station_access(db, user, ticket.station_id, "staff")
    return {"success": True, "data": _ticket(ticket)}


class TicketResolve(_Body):
    resolution_note: Optional[str] = None
    refund: bool = False
    refund_amount: Optional[float] = Field(None, allow_inf_nan=False)


@router.patch("/support-tickets/{ticket_id}/resolve")
async def resolve_ticket(
    ticket_id: str,
    body: TicketResolve,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ticket = await find_one(db, CarWashSupportTicket, CarWashSupportTicket.id == ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    await require_station_access(db, user, ticket.station_id, "staff")
    if ticket.status in ("resolved", "refunded"):
        raise HTTPException(status_code=400, detail="This ticket has already been resolved")

    if body.refund:
        if not body.refund_amount or body.refund_amount <= 0:
            raise HTTPException(status_code=400, detail="refund_amount must be positive")
        if ticket.refund_transaction_id:
            raise HTTPException(status_code=400, detail="A refund has already been issued for this ticket")
        # Money leaves only on a station admin's say-so, and never more than the
        # customer actually paid for that order (across all its tickets).
        await require_station_access(db, user, ticket.station_id, "admin")
        order = await find_one(db, CarWashOrder, CarWashOrder.id == ticket.order_id) if ticket.order_id else None
        if not order or order.user_id != ticket.user_id or order.station_id != ticket.station_id or not order.paid_at:
            raise HTTPException(status_code=400, detail="Only a ticket for a paid order can be refunded")
        paid = await sum_col(db, CarWashQrPayment, CarWashQrPayment.amount,
                             CarWashQrPayment.order_id == order.id, CarWashQrPayment.status == "paid")
        refunded = await sum_col(db, CarWashSupportTicket, CarWashSupportTicket.refund_amount,
                                 CarWashSupportTicket.order_id == order.id)
        left = (paid or 0) - (refunded or 0)
        if body.refund_amount > left:
            raise HTTPException(status_code=400, detail=f"The most you can refund for this order is ₦{left:,.0f}")

        wallet = await find_one(db, Wallet, Wallet.user_id == ticket.user_id)
        if not wallet:
            raise HTTPException(status_code=404, detail="Customer wallet not found")
        wallet.balance += body.refund_amount
        wallet.total_earnings += body.refund_amount
        wallet.updated_at = utcnow()
        await save(db, wallet)

        tx = Transaction(
            id=gen_uuid(), user=ticket.user_id, wallet_id=wallet.id, amount=body.refund_amount,
            type="car_wash_refund", status="completed", method="internal",
            reference=f"CARWASH-REFUND-{ticket.id}",
            description=f"Bami-Wash refund — ticket {ticket.id[:8]}", created_by=user.id,
        )
        await save(db, tx)

        ticket.status = "refunded"
        ticket.refund_amount = body.refund_amount
        ticket.refund_transaction_id = tx.id
    else:
        ticket.status = "resolved"

    ticket.resolution_note = body.resolution_note
    ticket.resolved_by = user.id
    ticket.resolved_at = utcnow()
    ticket.updated_at = utcnow()
    await save(db, ticket)
    return {"success": True, "data": _ticket(ticket)}


# ── daily wash records (photo of every car washed) ───────────────────────────

_PAYMENT_METHODS = ("cash", "transfer", "pos", "none")
_MAX_PHOTO_BYTES = 10 * 1024 * 1024
_LAGOS = timedelta(hours=1)   # West Africa Time: UTC+1 all year


def _record(r: CarWashRecord, worker_name: Optional[str] = None, repeat: bool = False) -> dict:
    return {
        "id": r.id, "station_id": r.station_id, "worker_id": r.worker_id, "worker_name": worker_name,
        "plate": r.plate, "photo_url": r.photo_url, "service_id": r.service_id,
        "service_name": r.service_name, "amount": r.amount, "payment_method": r.payment_method,
        # Marked as UTC so phones and browsers show local time, not UTC.
        "vehicle_type": r.vehicle_type, "list_price": r.list_price,
        "make": r.make, "model": r.model, "color": r.color,
        "customer_name": r.customer_name, "customer_phone": r.customer_phone,
        "below_price": r.list_price is not None and r.amount < r.list_price,
        "washed_at": r.washed_at.isoformat() + "Z", "voided": r.voided_at is not None,
        "void_reason": r.void_reason, "repeat_today": repeat,
    }


def _upload_photo(data: bytes, station_id: str) -> dict:
    cloudinary.config(cloud_name=settings.CLOUDINARY_CLOUD_NAME, api_key=settings.CLOUDINARY_API_KEY,
                      api_secret=settings.CLOUDINARY_API_SECRET)
    return cloudinary.uploader.upload(data, folder=f"bamihost/carwash/{station_id}", resource_type="image")


_PLATE_SYSTEM = (
    "You look at photos taken at a car wash in Nigeria. Reply with only JSON: "
    '{"plate": "...", "type": "...", "make": "...", "model": "...", "color": "..."}. '
    "plate: the characters of the main vehicle's plate number as printed, without the state name "
    'or slogan; use "NONE" if you cannot read every character with confidence. Never guess it. '
    "type: one of " + ", ".join(VEHICLE_TYPES) + ' (saloon includes hatchbacks), or "NONE". '
    "make and model: only when badges or the shape make them clear, otherwise an empty string. "
    "color: the main body colour in one or two words."
)


def _text(value, size: int) -> Optional[str]:
    """A tidied short text, or None for blanks and the model's ways of saying unknown."""
    out = " ".join(str(value or "").split())[:size]
    return None if out.lower() in ("", "none", "unknown", "n/a", "null") else out


def _parse_scan(answer: str) -> dict:
    """What the model saw; None for anything unclear."""
    match = re.search(r"\{.*?\}", answer, re.S)
    try:
        got = json.loads(match.group(0)) if match else {}
    except ValueError:
        got = {}
    kind = str(got.get("type", "")).strip().lower()
    return {"plate": _clean_plate(str(got.get("plate", "NONE"))), "vehicle_type": kind if kind in VEHICLE_TYPES else None,
            "make": _text(got.get("make"), 60), "model": _text(got.get("model"), 80), "color": _text(got.get("color"), 30)}


def _clean_plate(answer: str) -> Optional[str]:
    """The model's reply as a plate, or None when it is anything else."""
    plate = " ".join(answer.strip().strip(".\"'`*").upper().split())
    if plate == "NONE" or len(plate) > 15 or not re.fullmatch(r"[A-Z0-9][A-Z0-9 -]*", plate):
        return None
    return plate if 5 <= len(re.sub(r"[^A-Z0-9]", "", plate)) <= 12 else None


def _shrink(data: bytes) -> bytes:
    """Upright, at most 1600px JPEG: cheaper to read, and drops location metadata."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((1600, 1600))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


@router.post("/stations/{station_id}/plate-read")
async def read_plate(
    station_id: str,
    photo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Suggest the plate number in a photo. Only a suggestion: the worker confirms
    or retypes it, and nothing is saved here. Never fails the worker's flow."""
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    nothing = _parse_scan("")
    if not llm.can_read_images():
        return {"success": True, "data": {"available": False, **nothing}}
    data = await photo.read(_MAX_PHOTO_BYTES + 1)
    if len(data) > _MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large")
    try:
        jpeg = await run_in_threadpool(_shrink, data)
    except Exception:
        raise HTTPException(status_code=400, detail="A photo of the car is required")
    try:
        found = _parse_scan(await llm.read_image(
            _PLATE_SYSTEM, "Plate, type, make, model and colour?", jpeg, max_tokens=160))
    except Exception as e:  # noqa: BLE001 - the worker can always type it
        logger.warning("[CARWASH] plate reading failed: %s", e)
        found = nothing
    return {"success": True, "data": {"available": True, **found}}


@router.post("/stations/{station_id}/records", status_code=201)
async def create_wash_record(
    station_id: str,
    photo: UploadFile = File(...),
    plate: str = Form(...),
    client_ref: str = Form(..., min_length=8, max_length=64),
    amount: float = Form(0, ge=0, le=10_000_000, allow_inf_nan=False),
    payment_method: str = Form("cash"),
    service_id: Optional[str] = Form(None),
    vehicle_type: Optional[str] = Form(None),
    make: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
    customer_name: Optional[str] = Form(None),
    customer_phone: Optional[str] = Form(None),
    marketing_ok: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    worker_id, worker_name = user.id, user.name

    async def already_saved():
        return await find_one(db, CarWashRecord, CarWashRecord.worker_id == worker_id,
                              CarWashRecord.client_ref == client_ref)

    if existing := await already_saved():
        return {"success": True, "data": _record(existing, worker_name)}

    plate = " ".join(plate.upper().split())
    plate_key = re.sub(r"[^A-Z0-9]", "", plate)
    if not 3 <= len(plate_key) <= 12 or len(plate) > 20:
        raise HTTPException(status_code=400, detail="Enter the car's plate number")
    if payment_method not in _PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Choose how the customer paid")
    if payment_method == "none":
        amount = 0
    elif amount <= 0:
        raise HTTPException(status_code=400, detail="Enter the amount the customer paid")

    service = None
    if service_id:
        service = await find_one(db, CarWashService, CarWashService.id == service_id,
                                 CarWashService.station_id == station_id, CarWashService.is_active == True)
        if not service:
            raise HTTPException(status_code=404, detail="Service not found at this station")

    if vehicle_type and vehicle_type not in VEHICLE_TYPES:
        raise HTTPException(status_code=400, detail="Choose the car type")

    customer_phone = (customer_phone or "").strip()[:20] or None
    if customer_phone and len(phone_key(customer_phone)) < 10:
        raise HTTPException(status_code=400, detail="Check the customer's phone number, or leave it empty")

    data = await photo.read(_MAX_PHOTO_BYTES + 1)
    if len(data) > _MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large")
    try:
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        raise HTTPException(status_code=400, detail="A photo of the car is required")
    try:
        uploaded = await run_in_threadpool(_upload_photo, data, station_id)
    except Exception as e:  # noqa: BLE001
        logger.error("[CARWASH] photo upload failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't upload the photo. Please try again.")

    record = CarWashRecord(
        id=gen_uuid(), station_id=station_id, worker_id=worker_id, client_ref=client_ref,
        plate=plate, plate_key=plate_key, photo_url=uploaded["secure_url"],
        photo_public_id=uploaded.get("public_id"), service_id=service.id if service else None,
        service_name=service.name if service else None, amount=amount, payment_method=payment_method,
        washed_at=utcnow(), vehicle_type=vehicle_type or None,
        make=_text(make, 60), model=_text(model, 80), color=_text(color, 30),
        customer_name=_text(customer_name, 120), customer_phone=customer_phone,
        marketing_ok=bool(marketing_ok and customer_phone),
        list_price=_price_for(service, vehicle_type) if service else None,
    )
    try:
        await save(db, record)
    except IntegrityError:  # the same upload arrived twice at once
        await db.rollback()
        return {"success": True, "data": _record(await already_saved(), worker_name)}
    car = " ".join(x for x in (record.color, record.make, record.model) if x)
    await activity.record(db, station_id, user, "wash_recorded",
                          f"Washed {record.plate}{f' ({car})' if car else ''}: N{record.amount:,.0f} {record.payment_method}", record.id)
    return {"success": True, "data": _record(record, worker_name)}


@router.get("/stations/{station_id}/records")
async def list_wash_records(
    station_id: str,
    day: Optional[str] = None,   # YYYY-MM-DD in Nigerian time; default today
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Station admins see every record; a worker sees their own."""
    station = await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    try:
        date = datetime.strptime(day, "%Y-%m-%d") if day else (utcnow() + _LAGOS).replace(
            hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        raise HTTPException(status_code=400, detail="day must look like 2026-01-31")
    start = date - _LAGOS
    records = await find_all(db, CarWashRecord, CarWashRecord.station_id == station_id,
                             CarWashRecord.washed_at >= start, CarWashRecord.washed_at < start + timedelta(days=1),
                             order_by=CarWashRecord.washed_at.desc())
    # Repeats are judged across the whole station, even when a worker sees only their own.
    seen = Counter(r.plate_key for r in records if r.voided_at is None)
    is_admin = station_role(station, user) == "admin"
    if not is_admin:
        records = [r for r in records if r.worker_id == user.id]

    names = {}
    for wid in {r.worker_id for r in records}:
        w = await db.get(User, wid)
        names[wid] = w.name if w else None
    live = [r for r in records if r.voided_at is None]
    by_method = {m: sum(r.amount for r in live if r.payment_method == m) for m in _PAYMENT_METHODS if m != "none"}
    return {
        "success": True,
        "day": date.strftime("%Y-%m-%d"),
        "summary": {"cars": len(live), "amount": sum(r.amount for r in live), **by_method,
                    "types": [{"type": t, "cars": n} for t, n in Counter(r.vehicle_type for r in live if r.vehicle_type).most_common()]},
        "data": [_record(r, names.get(r.worker_id), r.voided_at is None and seen[r.plate_key] > 1) for r in records],
    }


class RecordVoid(_Body):
    reason: str = Field(min_length=3, max_length=500)


@router.patch("/records/{record_id}/void")
async def void_wash_record(
    record_id: str,
    body: RecordVoid,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = await find_one(db, CarWashRecord, CarWashRecord.id == record_id)
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")
    await require_station_access(db, user, record.station_id, "admin")
    if record.voided_at:
        raise HTTPException(status_code=400, detail="This record is already cancelled")
    record.voided_at = utcnow()
    record.voided_by = user.id
    record.void_reason = body.reason.strip()
    await save(db, record)
    await activity.record(db, record.station_id, user, "wash_cancelled", f"Cancelled wash of {record.plate}: {record.void_reason}", record.id)
    return {"success": True, "data": _record(record)}


@router.get("/stations/{station_id}/statistics")
async def wash_statistics(
    station_id: str,
    days: int = Query(30, ge=1, le=366),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Station admin only: totals, car types and the cars that come most often."""
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    records = await find_all(db, CarWashRecord, CarWashRecord.station_id == station_id,
                             CarWashRecord.voided_at == None,  # noqa: E711
                             CarWashRecord.washed_at >= utcnow() - timedelta(days=days),
                             order_by=CarWashRecord.washed_at.asc())
    cars: dict[str, dict] = {}
    for r in records:
        car = cars.setdefault(r.plate_key, {"visits": 0, "amount": 0})
        car.update(plate=r.plate, visits=car["visits"] + 1, amount=car["amount"] + r.amount,
                   last_visit=r.washed_at.isoformat() + "Z",
                   vehicle_type=r.vehicle_type or car.get("vehicle_type"))
    frequent = sorted((c for c in cars.values() if c["visits"] > 1), key=lambda c: (-c["visits"], -c["amount"]))
    types = Counter(r.vehicle_type or "unknown" for r in records)
    return {"success": True, "data": {
        "days": days, "washes": len(records), "amount": sum(r.amount for r in records),
        "unique_cars": len(cars), "returning_cars": len(frequent),
        "below_price": sum(1 for r in records if r.list_price is not None and r.amount < r.list_price),
        "types": [{"type": t, "cars": n} for t, n in types.most_common()],
        "frequent": frequent[:20],
    }}


# ── one person, several businesses ───────────────────────────────────────────

async def _admin_stations(db: AsyncSession, user: User) -> list[CarWashStation]:
    items = await find_all(db, CarWashStation, CarWashStation.is_active == True,
                           order_by=CarWashStation.name.asc())
    return [s for s in items if station_role(s, user) == "admin"]


def _member_ids(station: CarWashStation) -> set:
    return {m.get("user_id") for m in (station.members or []) if isinstance(m, dict)}


@router.get("/team/{user_id}")
async def get_team_member(user_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(get_current_user)):
    """Which of the caller's businesses this staff member works in."""
    mine = await _admin_stations(db, actor)
    if not any(user_id in _member_ids(s) for s in mine):
        raise HTTPException(status_code=404, detail="Staff member not found")
    return {"success": True, "data": [
        {"id": s.id, "name": s.name, "kind": s.kind, "assigned": user_id in _member_ids(s),
         "is_owner": s.owner == user_id} for s in mine]}


class TeamAssign(_Body):
    station_ids: list[str]


@router.put("/team/{user_id}")
async def set_team_member(user_id: str, body: TeamAssign, db: AsyncSession = Depends(get_db),
                          actor: User = Depends(get_current_user)):
    """Set which of the caller's businesses someone works in. Only people already
    on the caller's team can be moved around, and only among businesses the caller
    administers; other owners' businesses are never touched."""
    mine = await _admin_stations(db, actor)
    if not any(user_id in _member_ids(s) for s in mine):
        raise HTTPException(status_code=404, detail="Staff member not found")
    wanted = set(body.station_ids)
    if wanted - {s.id for s in mine}:
        raise HTTPException(status_code=404, detail="Business not found")
    person = await db.get(User, user_id)
    if not person or not person.is_active:
        raise HTTPException(status_code=404, detail="Staff member not found")
    changes = []
    for s in mine:
        has = user_id in _member_ids(s)
        if s.id in wanted and not has and s.owner != user_id:
            s.members = [*(s.members or []), {"user_id": user_id, "email": person.email, "role": "staff"}]
        elif s.id not in wanted and has:
            s.members = [m for m in s.members if not (isinstance(m, dict) and m.get("user_id") == user_id)]
        else:
            continue
        s.updated_by, s.updated_at = actor.id, utcnow()
        db.add(s)
        changes.append((s.id, "staff_added" if s.id in wanted else "staff_removed",
                        f"{'Added' if s.id in wanted else 'Removed'} {person.name}"))
    await db.commit()
    for station_id, action, summary in changes:
        await activity.record(db, station_id, actor, action, summary, user_id)
    return {"success": True, "message": "Businesses updated"}


# ── returning cars, customers, diary ─────────────────────────────────────────

@router.get("/stations/{station_id}/cars/{plate}")
async def known_car(station_id: str, plate: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """What we already know about a car that has been here before, to fill the form."""
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "staff")
    key = re.sub(r"[^A-Z0-9]", "", plate.upper())
    visits = await find_all(db, CarWashRecord, CarWashRecord.station_id == station_id, CarWashRecord.plate_key == key,
                            CarWashRecord.voided_at == None,  # noqa: E711
                            order_by=CarWashRecord.washed_at.desc()) if key else []
    if not visits:
        return {"success": True, "data": {"visits": 0}}
    latest = lambda field: next((getattr(v, field) for v in visits if getattr(v, field)), None)
    contact = next((v for v in visits if v.customer_phone), None)
    return {"success": True, "data": {
        "visits": len(visits), "last_visit": visits[0].washed_at.isoformat() + "Z",
        "vehicle_type": latest("vehicle_type"), "make": latest("make"), "model": latest("model"), "color": latest("color"),
        "customer_name": latest("customer_name"), "customer_phone": contact.customer_phone if contact else None,
        "marketing_ok": bool(contact and contact.marketing_ok)}}


@router.get("/ai-status")
async def ai_status(user: User = Depends(get_current_user)):
    return {"success": True, "data": {"image_recognition": llm.can_read_images(), "text": llm.is_configured()}}


@router.get("/stations/{station_id}/activity")
async def station_activity(station_id: str, day: Optional[str] = None, db: AsyncSession = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Everything that happened on a day (Nigerian time). Station admin only."""
    await _get_station_or_404(db, station_id)
    await require_station_access(db, user, station_id, "admin")
    try:
        date = datetime.strptime(day, "%Y-%m-%d") if day else (utcnow() + _LAGOS).replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        raise HTTPException(status_code=400, detail="day must look like 2026-01-31")
    start = date - _LAGOS
    items = await find_all(db, StationActivity, StationActivity.station_id == station_id,
                           StationActivity.at >= start, StationActivity.at < start + timedelta(days=1),
                           order_by=StationActivity.at.desc())
    return {"success": True, "day": date.strftime("%Y-%m-%d"), "data": [
        {"id": a.id, "actor_name": a.actor_name, "action": a.action, "summary": a.summary,
         "at": a.at.isoformat() + "Z"} for a in items]}


async def _customers(db: AsyncSession, user: User) -> tuple[list[dict], list[CarWashStation]]:
    """People who left a phone number at any business the caller administers."""
    mine = await _admin_stations(db, user)
    ids = [s.id for s in mine]
    if not ids:
        return [], mine
    washes = await find_all(db, CarWashRecord, CarWashRecord.station_id.in_(ids),
                            CarWashRecord.customer_phone != None, CarWashRecord.voided_at == None)  # noqa: E711
    charges = await find_all(db, ChargeTicket, ChargeTicket.station_id.in_(ids), ChargeTicket.status != "void")
    names = {s.id: s.name for s in mine}
    visits = [(r.washed_at, r.customer_phone, r.customer_name, r.station_id, " ".join(x for x in (r.make, r.model) if x) or r.plate,
               r.amount, r.marketing_ok) for r in washes]
    visits += [(t.received_at, t.customer_phone, t.customer_name, t.station_id, " ".join(x for x in (t.brand, t.model) if x) or t.device_type,
                t.amount_paid or 0, t.marketing_ok) for t in charges]
    people: dict[str, dict] = {}
    for at, phone, name, station_id, item, amount, ok in sorted(visits, key=lambda v: v[0]):
        p = people.setdefault(phone_key(phone), {"key": phone_key(phone), "name": None, "visits": 0, "amount": 0,
                                                 "businesses": [], "items": []})
        # The latest visit decides: a customer who now says no is no longer messaged.
        p.update(phone=phone, name=name or p["name"], last_visit=at.isoformat() + "Z", marketing_ok=bool(ok))
        p["visits"] += 1
        p["amount"] += amount
        if names[station_id] not in p["businesses"]:
            p["businesses"].append(names[station_id])
        if item and item not in p["items"]:
            p["items"] = [*p["items"], item][-4:]
    return sorted(people.values(), key=lambda p: p["last_visit"], reverse=True), mine


@router.get("/customers")
async def list_customers(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    people, mine = await _customers(db, user)
    if not mine:
        raise HTTPException(status_code=403, detail="Only a business owner can see customers")
    return {"success": True, "data": people}


class MessageDraft(_Body):
    about: str = Field(min_length=3, max_length=300)


@router.post("/customers/draft")
async def draft_message(body: MessageDraft, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """AI writes a suggestion from the owner's topic. No customer data is sent."""
    mine = await _admin_stations(db, user)
    if not mine:
        raise HTTPException(status_code=403, detail="Only a business owner can message customers")
    if not llm.is_configured():
        raise HTTPException(status_code=503, detail="AI is not set up on the server")
    try:
        text = await llm.text(
            "Write one friendly SMS to customers of a small Nigerian business, under 140 characters, plain text, "
            "no links, no emojis, and do not invent prices, dates or offers that were not given. Reply with the message only.",
            f"Business names: {', '.join(s.name for s in mine[:3])}. Tell them about: {body.about}", max_tokens=120)
    except Exception as e:  # noqa: BLE001
        logger.warning("[CUSTOMERS] draft failed: %s", e)
        raise HTTPException(status_code=502, detail="The AI couldn't write it just now. Type your own message.")
    return {"success": True, "data": {"message": text.strip().strip('"')[:300]}}


_MAX_RECIPIENTS = 100
_MAX_BROADCASTS_PER_DAY = 3


class Broadcast(_Body):
    message: str = Field(min_length=10, max_length=300)
    keys: list[str] = Field(min_length=1, max_length=_MAX_RECIPIENTS)


@router.post("/customers/message")
async def message_customers(body: Broadcast, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Text chosen customers. Only those who agreed to offers are ever messaged."""
    people, mine = await _customers(db, user)
    if not mine:
        raise HTTPException(status_code=403, detail="Only a business owner can message customers")
    chosen = [p for p in people if p["key"] in set(body.keys) and p["marketing_ok"]]
    if not chosen:
        raise HTTPException(status_code=400, detail="None of those customers has agreed to receive offers")
    if not sms_service.is_configured():
        raise HTTPException(status_code=503, detail="SMS is not set up on the server")
    recent = await count(db, StationActivity, StationActivity.actor_id == user.id, StationActivity.action == "message_sent",
                         StationActivity.at >= utcnow() - timedelta(days=1))
    if recent >= _MAX_BROADCASTS_PER_DAY:
        raise HTTPException(status_code=429, detail=f"You can send {_MAX_BROADCASTS_PER_DAY} customer messages a day")
    message = f"{body.message.strip()} Reply STOP to opt out."
    sent = 0
    # Written first, so the daily limit holds even if sending is interrupted.
    await activity.record(db, mine[0].id, user, "message_sent", f"Message to {len(chosen)} customers: {body.message.strip()}")
    for p in chosen:
        try:
            sent += bool((await sms_service.send_sms(p["phone"], message)).get("success"))
        except Exception as e:  # noqa: BLE001
            logger.warning("[CUSTOMERS] SMS failed: %s", e)
    return {"success": True, "data": {"chosen": len(chosen), "sent": sent, "skipped": len(set(body.keys)) - len(chosen)}}
