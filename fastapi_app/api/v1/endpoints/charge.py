"""Phone charging business ("Bami Charge"): an attendant takes in a device, charges it,
and hands it back against a pickup code. Stations, staff and access rules are the
car wash ones (CarWashStation with kind="charging", see carwash.py and core/authz.py)."""
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
from collections import Counter
from datetime import datetime, timedelta
from typing import Optional

import cloudinary, cloudinary.uploader
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.endpoints.carwash import _Body, _get_station_or_404, _shrink
from core.authz import require_station_access, station_role
from core.config import settings
from core.contact_unique import phone_key
from core.database import get_db
from core.db_helpers import find_all, find_one, save
from core.security import get_current_user
from models.base import gen_uuid
from models.carwash import CarWashStation, ChargeTicket
from models.transaction import Transaction
from models.user import User
from models.wallet import Wallet
from services import llm
from utils import activity, sms_service
from utils.time_utils import utcnow

router = APIRouter(prefix="/charge", tags=["Phone Charging"])
logger = logging.getLogger("bamihost")

DEVICE_TYPES = ("phone", "tablet", "powerbank", "laptop", "other")
CHARGE_TYPES = ("standard", "fast")
PAYMENT_METHODS = ("cash", "transfer", "pos", "wallet", "none")
_MAX_PHOTO_BYTES = 10 * 1024 * 1024
_MAX_CODE_TRIES = 5
_MAX_RESENDS = 3
_LAGOS = timedelta(hours=1)
DEFAULT_OVERDUE_HOURS = 12


# ── helpers ─────────────────────────────────────────────────────────────────

async def _station(db: AsyncSession, user: User, station_id: str, role: str = "staff") -> CarWashStation:
    station = await _get_station_or_404(db, station_id)
    if station.kind != "charging":
        raise HTTPException(status_code=404, detail="Station not found")
    await require_station_access(db, user, station_id, role)
    return station


def _hash(ticket_id: str, code: str) -> str:
    return hashlib.sha256(f"{ticket_id}:{code}".encode()).hexdigest()


def _price(station: CarWashStation, device_type: str, charge_type: str) -> float:
    return float((((station.settings or {}).get("prices") or {}).get(device_type) or {}).get(charge_type) or 0)


def _overdue_hours(station: CarWashStation) -> int:
    return int((station.settings or {}).get("overdue_hours") or DEFAULT_OVERDUE_HOURS)


def _ticket(t: ChargeTicket, worker: Optional[str] = None, overdue_hours: int = DEFAULT_OVERDUE_HOURS) -> dict:
    now = utcnow()
    return {
        "id": t.id, "station_id": t.station_id, "worker_name": worker, "tag": t.tag, "slot": t.slot,
        "device_type": t.device_type, "charge_type": t.charge_type, "brand": t.brand, "model": t.model,
        "condition": t.condition, "color": t.color, "photo_url": t.photo_url,
        "customer_name": t.customer_name, "customer_phone": t.customer_phone,
        "price": t.price, "amount_paid": t.amount_paid, "payment_method": t.payment_method,
        "below_price": t.status == "collected" and t.amount_paid is not None and t.amount_paid < t.price,
        "status": t.status,
        "received_at": t.received_at.isoformat() + "Z",
        "ready_at": t.ready_at.isoformat() + "Z" if t.ready_at else None,
        "collected_at": t.collected_at.isoformat() + "Z" if t.collected_at else None,
        "collected_note": t.collected_note, "void_reason": t.void_reason,
        "overdue": t.status in ("charging", "ready") and now - t.received_at > timedelta(hours=overdue_hours),
    }


def _label(t: ChargeTicket) -> str:
    return " ".join(x for x in (t.color, t.brand, t.model) if x) or t.device_type


async def _notify(phone: str, message: str) -> bool:
    try:
        return bool((await sms_service.send_sms(phone, message)).get("success"))
    except Exception as e:  # noqa: BLE001 - texting must never break the attendant's flow
        logger.warning("[CHARGE] SMS failed: %s", e)
        return False


def _upload(data: bytes, station_id: str) -> dict:
    cloudinary.config(cloud_name=settings.CLOUDINARY_CLOUD_NAME, api_key=settings.CLOUDINARY_API_KEY,
                      api_secret=settings.CLOUDINARY_API_SECRET)
    return cloudinary.uploader.upload(data, folder=f"bamihost/charge/{station_id}", resource_type="image")


async def _customer_wallet(db: AsyncSession, key: str) -> Wallet:
    """The wallet of the one active account on the customer's phone number."""
    users = [u for u in (await db.execute(select(User).where(User.is_active == True, User.phone.like(f"%{key[-4:]}%")))).scalars()
             if phone_key(u.phone) == key]
    if len(users) != 1:
        raise HTTPException(status_code=400, detail="This number has no Bami wallet we can charge. Take another payment."
                            if not users else "More than one account uses this number. Take another payment.")
    wallet = await find_one(db, Wallet, Wallet.user_id == users[0].id, Wallet.is_active == True)
    if not wallet:
        raise HTTPException(status_code=400, detail="This number has no Bami wallet we can charge. Take another payment.")
    return wallet


async def _pay_from_wallet(db: AsyncSession, ticket: ChargeTicket, station_name: str, actor_id: str, note=None) -> None:
    """Close the ticket and take the set price from the customer's wallet in one
    transaction. Both updates are conditional, so a double tap cannot pay twice
    and the balance cannot go negative."""
    wallet = await _customer_wallet(db, ticket.customer_key)
    ticket_id, price, wallet_id, owner_id = ticket.id, ticket.price, wallet.id, wallet.user_id
    now = utcnow()
    closed = await db.execute(update(ChargeTicket)
        .where(ChargeTicket.id == ticket_id, ChargeTicket.status.in_(("charging", "ready")))
        .values(status="collected", collected_at=now, collected_by=actor_id, amount_paid=price,
                payment_method="wallet", collected_note=note)
        .execution_options(synchronize_session=False))
    if not closed.rowcount:
        await db.rollback()
        raise HTTPException(status_code=400, detail="This device has already been handed over")
    taken = await db.execute(update(Wallet).where(Wallet.id == wallet_id, Wallet.balance >= price)
        .values(balance=Wallet.balance - price, total_spent=Wallet.total_spent + price, updated_at=now)
        .execution_options(synchronize_session=False))
    if not taken.rowcount:
        await db.rollback()
        raise HTTPException(status_code=400, detail="The customer's wallet balance is too low")
    db.add(Transaction(id=gen_uuid(), user=owner_id, wallet_id=wallet_id, amount=price, type="phone_charge_payment",
                       status="completed", method="wallet", reference=f"CHARGE-{ticket_id}",
                       description=f"{station_name}: charging payment", created_by=actor_id))
    await db.commit()
    await db.refresh(ticket)


async def _names(db: AsyncSession, ids) -> dict:
    out = {}
    for wid in set(ids):
        w = await db.get(User, wid)
        out[wid] = w.name if w else None
    return out


# ── settings: prices, slots, overdue time (station admin) ────────────────────

class ChargeSettings(_Body):
    prices: dict[str, dict[str, float]] = {}
    slots: int = Field(20, ge=1, le=500)
    overdue_hours: int = Field(DEFAULT_OVERDUE_HOURS, ge=1, le=240)


@router.put("/stations/{station_id}/settings")
async def save_settings(station_id: str, body: ChargeSettings, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    station = await _station(db, user, station_id, "admin")
    for device, by_charge in body.prices.items():
        if device not in DEVICE_TYPES or any(c not in CHARGE_TYPES or not 0 <= p <= 1_000_000 for c, p in by_charge.items()):
            raise HTTPException(status_code=400, detail="Check the prices")
    station.settings = {**(station.settings or {}), **body.model_dump()}
    station.updated_by, station.updated_at = user.id, utcnow()
    await save(db, station)
    await activity.record(db, station_id, user, "price_set", "Changed charging prices and settings")
    return {"success": True, "data": station.settings}


# ── AI: read the device from its photo ───────────────────────────────────────

_SCAN_SYSTEM = (
    "You look at a photo of an electronic device handed in for charging at a charging point. "
    'Reply with only JSON: {"device_type": "...", "brand": "...", "model": "...", "color": "...", "condition": "..."}. '
    "device_type is one of " + ", ".join(DEVICE_TYPES) + ". brand and model: only if you can see or "
    "clearly recognise them, otherwise an empty string. condition: one short sentence about visible "
    'damage such as cracks, dents or missing parts, or "No visible damage". Never invent details.'
)


def _parse_device(answer: str) -> dict:
    match = re.search(r"\{.*?\}", answer, re.S)
    try:
        got = json.loads(match.group(0)) if match else {}
    except ValueError:
        got = {}
    clean = lambda v, n: " ".join(str(v or "").split())[:n] or None
    kind = str(got.get("device_type", "")).strip().lower()
    return {"device_type": kind if kind in DEVICE_TYPES else None, "brand": clean(got.get("brand"), 60),
            "model": clean(got.get("model"), 80), "color": clean(got.get("color"), 30), "condition": clean(got.get("condition"), 200)}


@router.post("/stations/{station_id}/scan")
async def scan_device(station_id: str, photo: UploadFile = File(...), db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """A suggestion only; the attendant checks it. Never fails the drop-off."""
    await _station(db, user, station_id)
    empty = {"device_type": None, "brand": None, "model": None, "color": None, "condition": None}
    if not llm.can_read_images():
        return {"success": True, "data": {"available": False, **empty}}
    data = await photo.read(_MAX_PHOTO_BYTES + 1)
    if len(data) > _MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large")
    try:
        jpeg = await run_in_threadpool(_shrink, data)
    except Exception:
        raise HTTPException(status_code=400, detail="A photo of the device is required")
    try:
        found = _parse_device(await llm.read_image(_SCAN_SYSTEM, "What is this device?", jpeg, max_tokens=160))
    except Exception as e:  # noqa: BLE001
        logger.warning("[CHARGE] device scan failed: %s", e)
        found = empty
    return {"success": True, "data": {"available": True, **found}}


# ── tickets ──────────────────────────────────────────────────────────────────

@router.post("/stations/{station_id}/tickets", status_code=201)
async def create_ticket(
    station_id: str,
    photo: UploadFile = File(...),
    client_ref: str = Form(..., min_length=8, max_length=64),
    customer_phone: str = Form(...),
    customer_name: Optional[str] = Form(None),
    device_type: str = Form("phone"),
    charge_type: str = Form("standard"),
    brand: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    condition: Optional[str] = Form(None),
    slot: Optional[str] = Form(None),
    color: Optional[str] = Form(None),
    marketing_ok: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    station = await _station(db, user, station_id)
    existing = await find_one(db, ChargeTicket, ChargeTicket.worker_id == user.id, ChargeTicket.client_ref == client_ref)
    if existing:   # a retried upload: saved once
        return {"success": True, "data": _ticket(existing, user.name, _overdue_hours(station))}
    if device_type not in DEVICE_TYPES or charge_type not in CHARGE_TYPES:
        raise HTTPException(status_code=400, detail="Choose the device and charge type")
    key = phone_key(customer_phone)
    if len(key) < 10:
        raise HTTPException(status_code=400, detail="Enter the customer's phone number")
    slot = (slot or "").strip()[:20] or None

    active = await find_all(db, ChargeTicket, ChargeTicket.station_id == station_id,
                            ChargeTicket.status.in_(("charging", "ready")))
    if slot and any(t.slot == slot for t in active):
        raise HTTPException(status_code=409, detail=f"Slot {slot} is already in use")
    taken = {t.tag for t in active}
    tag = next(n for n in range(1, len(taken) + 2) if n not in taken)   # smallest free sticker number

    data = await photo.read(_MAX_PHOTO_BYTES + 1)
    if len(data) > _MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large")
    try:
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        raise HTTPException(status_code=400, detail="A photo of the device is required")
    try:
        uploaded = await run_in_threadpool(_upload, data, station_id)
    except Exception as e:  # noqa: BLE001
        logger.error("[CHARGE] photo upload failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't upload the photo. Please try again.")

    ticket_id, code = gen_uuid(), f"{secrets.randbelow(1_000_000):06d}"
    clean = lambda v, n: " ".join((v or "").split())[:n] or None
    ticket = ChargeTicket(
        id=ticket_id, station_id=station_id, worker_id=user.id, client_ref=client_ref, tag=tag, slot=slot,
        device_type=device_type, charge_type=charge_type, brand=clean(brand, 60), model=clean(model, 80),
        condition=clean(condition, 200), color=clean(color, 30), marketing_ok=marketing_ok, photo_url=uploaded["secure_url"], photo_public_id=uploaded.get("public_id"),
        customer_name=clean(customer_name, 120), customer_phone=customer_phone.strip()[:20], customer_key=key,
        price=_price(station, device_type, charge_type), code_hash=_hash(ticket_id, code), received_at=utcnow(),
    )
    try:
        await save(db, ticket)
    except IntegrityError:
        await db.rollback()
        return {"success": True, "data": _ticket(await find_one(db, ChargeTicket, ChargeTicket.worker_id == user.id,
                                                              ChargeTicket.client_ref == client_ref), user.name)}
    texted = await _notify(ticket.customer_phone,
        f"{station.name}: we have your {device_type} (tag {tag}). Pickup code: {code}. "
        f"Price: N{ticket.price:,.0f}. Show this code to collect it.")
    if texted:
        ticket.code_texted = True
        await save(db, ticket)
    await activity.record(db, station_id, user, "device_in", f"Took in tag {tag}: {_label(ticket)}, price N{ticket.price:,.0f}", ticket.id)
    out = _ticket(ticket, user.name, _overdue_hours(station))
    # The code is shown to the attendant only when the customer could not be texted.
    return {"success": True, "data": out, "code_texted": texted, "code": None if texted else code}


@router.get("/stations/{station_id}/tickets")
async def list_tickets(
    station_id: str,
    scope: str = Query("active", pattern="^(active|day)$"),
    day: Optional[str] = None,   # YYYY-MM-DD, Nigerian time (scope=day)
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """active = every device still here (all attendants need this to hand over shifts).
    day = history: admins see all, an attendant sees their own."""
    station = await _station(db, user, station_id)
    if scope == "active":
        items = await find_all(db, ChargeTicket, ChargeTicket.station_id == station_id,
                               ChargeTicket.status.in_(("charging", "ready")), order_by=ChargeTicket.received_at.asc())
    else:
        try:
            date = datetime.strptime(day, "%Y-%m-%d") if day else (utcnow() + _LAGOS).replace(hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            raise HTTPException(status_code=400, detail="day must look like 2026-01-31")
        start = date - _LAGOS
        items = await find_all(db, ChargeTicket, ChargeTicket.station_id == station_id,
                               ChargeTicket.received_at >= start, ChargeTicket.received_at < start + timedelta(days=1),
                               order_by=ChargeTicket.received_at.desc())
        if station_role(station, user) != "admin":
            items = [t for t in items if t.worker_id == user.id]
    names = await _names(db, (t.worker_id for t in items))
    live = [t for t in items if t.status != "void"]
    return {"success": True, "slots": int((station.settings or {}).get("slots") or 0),
            "summary": {"devices": len(live), "amount": sum(t.amount_paid or 0 for t in live)},
            "data": [_ticket(t, names.get(t.worker_id), _overdue_hours(station)) for t in items]}


async def _ticket_for(db, user, ticket_id, role="staff"):
    ticket = await find_one(db, ChargeTicket, ChargeTicket.id == ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket, await _station(db, user, ticket.station_id, role)


@router.patch("/tickets/{ticket_id}/ready")
async def mark_ready(ticket_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ticket, station = await _ticket_for(db, user, ticket_id)
    if ticket.status != "charging":
        raise HTTPException(status_code=400, detail=f"This device is already {ticket.status}")
    ticket.status, ticket.ready_at = "ready", utcnow()
    await save(db, ticket)
    await activity.record(db, station.id, user, "device_ready", f"Tag {ticket.tag} ready: {_label(ticket)}", ticket.id)
    await _notify(ticket.customer_phone, f"{station.name}: your {ticket.device_type} (tag {ticket.tag}) is fully charged "
                                         f"and ready. Bring your pickup code.")
    return {"success": True, "data": _ticket(ticket, overdue_hours=_overdue_hours(station))}


class Collect(_Body):
    code: Optional[str] = None
    amount: float = Field(0, ge=0, le=1_000_000, allow_inf_nan=False)
    payment_method: str = "cash"
    override_reason: Optional[str] = None   # station admin only: collected without the code


@router.post("/tickets/{ticket_id}/collect")
async def collect(ticket_id: str, body: Collect, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ticket, station = await _ticket_for(db, user, ticket_id)
    if ticket.status not in ("charging", "ready"):
        raise HTTPException(status_code=400, detail=f"This device is already {ticket.status}")
    if body.payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="Choose how the customer paid")
    if body.payment_method == "wallet":
        # The customer's own code is the permission to take money from their wallet.
        if body.override_reason:
            raise HTTPException(status_code=400, detail="A wallet payment needs the customer's pickup code")
        if ticket.price <= 0:
            raise HTTPException(status_code=400, detail="No price is set for this device. Take another payment.")
        if not ticket.code_texted:
            raise HTTPException(status_code=400, detail="Text the customer a new code first, then try the wallet again")
    elif body.payment_method != "none" and body.amount <= 0:
        raise HTTPException(status_code=400, detail="Enter the amount the customer paid")
    note = None
    if body.override_reason:
        if station_role(station, user) != "admin" or len(body.override_reason.strip()) < 3:
            raise HTTPException(status_code=403, detail="Only the station admin can hand over without the code, with a reason")
        note = f"Handed over without the code: {body.override_reason.strip()}"
    else:
        if ticket.code_attempts >= _MAX_CODE_TRIES:
            raise HTTPException(status_code=429, detail="Too many wrong codes. Ask the station admin.")
        ticket.code_attempts += 1
        await save(db, ticket)
        if not body.code or not hmac.compare_digest(_hash(ticket.id, body.code.strip()), ticket.code_hash):
            raise HTTPException(status_code=400, detail="That code is not right")
    if body.payment_method == "wallet":
        await _pay_from_wallet(db, ticket, station.name, user.id)
        await activity.record(db, station.id, user, "device_out", f"Handed over tag {ticket.tag}: N{ticket.amount_paid:,.0f} wallet", ticket.id)
        return {"success": True, "data": _ticket(ticket, overdue_hours=_overdue_hours(station))}
    ticket.status, ticket.collected_at, ticket.collected_by, ticket.collected_note = "collected", utcnow(), user.id, note
    ticket.amount_paid = 0 if body.payment_method == "none" else body.amount
    ticket.payment_method = body.payment_method
    await save(db, ticket)
    await activity.record(db, station.id, user, "device_out",
                          f"Handed over tag {ticket.tag}: N{ticket.amount_paid:,.0f} {ticket.payment_method}{'. ' + note if note else ''}", ticket.id)
    return {"success": True, "data": _ticket(ticket, overdue_hours=_overdue_hours(station))}


@router.post("/tickets/{ticket_id}/resend-code")
async def resend_code(ticket_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """A new code, texted to the customer's own number. Never shown to staff."""
    ticket, station = await _ticket_for(db, user, ticket_id)
    if ticket.status not in ("charging", "ready"):
        raise HTTPException(status_code=400, detail=f"This device is already {ticket.status}")
    if ticket.code_resends >= _MAX_RESENDS:
        raise HTTPException(status_code=429, detail="Too many new codes. Ask the station admin.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    if not await _notify(ticket.customer_phone, f"{station.name}: your new pickup code is {code} (tag {ticket.tag})."):
        raise HTTPException(status_code=502, detail="Couldn't text the customer. Try again, or ask the station admin.")
    ticket.code_hash, ticket.code_attempts, ticket.code_resends = _hash(ticket.id, code), 0, ticket.code_resends + 1
    ticket.code_texted = True
    await save(db, ticket)
    await activity.record(db, station.id, user, "code_resent", f"New pickup code texted for tag {ticket.tag}", ticket.id)
    return {"success": True, "message": "New code sent to the customer"}


class Void(_Body):
    reason: str = Field(min_length=3, max_length=500)


@router.patch("/tickets/{ticket_id}/void")
async def void_ticket(ticket_id: str, body: Void, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    ticket, station = await _ticket_for(db, user, ticket_id, "admin")
    if ticket.status == "void":
        raise HTTPException(status_code=400, detail="This ticket is already cancelled")
    refund = ticket.amount_paid if ticket.status == "collected" and ticket.payment_method == "wallet" else 0
    previous, reason = ticket.status, body.reason.strip()
    done = await db.execute(update(ChargeTicket).where(ChargeTicket.id == ticket.id, ChargeTicket.status == previous)
        .values(status="void", voided_at=utcnow(), voided_by=user.id, void_reason=reason)
        .execution_options(synchronize_session=False))
    if not done.rowcount:
        await db.rollback()
        raise HTTPException(status_code=409, detail="This ticket just changed. Try again.")
    if refund:   # cancelling a wallet-paid ticket gives the money back
        paid = await find_one(db, Transaction, Transaction.reference == f"CHARGE-{ticket.id}",
                              Transaction.type == "phone_charge_payment")
        wallet = await db.get(Wallet, paid.wallet_id) if paid else None
        if wallet:
            await db.execute(update(Wallet).where(Wallet.id == wallet.id)
                .values(balance=Wallet.balance + paid.amount, total_spent=Wallet.total_spent - paid.amount, updated_at=utcnow())
                .execution_options(synchronize_session=False))
            db.add(Transaction(id=gen_uuid(), user=paid.user, wallet_id=wallet.id, amount=paid.amount,
                               type="phone_charge_refund", status="completed", method="wallet",
                               reference=f"CHARGE-REFUND-{ticket.id}", description=f"{station.name}: charging refund",
                               created_by=user.id))
    await db.commit()
    await db.refresh(ticket)
    await activity.record(db, station.id, user, "device_cancelled",
                          f"Cancelled tag {ticket.tag}: {reason}{f'. N{refund:,.0f} refunded' if refund else ''}", ticket.id)
    return {"success": True, "data": _ticket(ticket, overdue_hours=_overdue_hours(station))}


# ── statistics and the AI summary (station admin) ────────────────────────────

async def _stats(db, station: CarWashStation, days: int) -> dict:
    items = await find_all(db, ChargeTicket, ChargeTicket.station_id == station.id, ChargeTicket.status != "void",
                           ChargeTicket.received_at >= utcnow() - timedelta(days=days), order_by=ChargeTicket.received_at.asc())
    done = [t for t in items if t.status == "collected"]
    wait = [(t.collected_at - t.received_at).total_seconds() / 60 for t in done]
    hours = Counter(((t.received_at + _LAGOS).hour) for t in items)
    customers: dict[str, dict] = {}
    for t in items:
        c = customers.setdefault(t.customer_key, {"visits": 0, "amount": 0})
        c.update(name=t.customer_name, phone=t.customer_phone, visits=c["visits"] + 1,
                 amount=c["amount"] + (t.amount_paid or 0), last_visit=t.received_at.isoformat() + "Z")
    hours_limit = _overdue_hours(station)
    return {
        "days": days, "devices": len(items), "collected": len(done), "amount": sum(t.amount_paid or 0 for t in done),
        "below_price": sum(1 for t in done if (t.amount_paid or 0) < t.price),
        "average_minutes": round(sum(wait) / len(wait)) if wait else None,
        "devices_by_type": [{"type": k, "count": n} for k, n in Counter(t.device_type for t in items).most_common()],
        "busy_hours": [{"hour": h, "count": hours[h]} for h in range(24)],
        "returning_customers": sum(1 for c in customers.values() if c["visits"] > 1),
        "frequent": sorted((c for c in customers.values() if c["visits"] > 1), key=lambda c: -c["visits"])[:20],
        "overdue": [_ticket(t, None, hours_limit) for t in items if t.status in ("charging", "ready")
                    and utcnow() - t.received_at > timedelta(hours=hours_limit)],
    }


@router.get("/stations/{station_id}/statistics")
async def statistics(station_id: str, days: int = Query(30, ge=1, le=366), db: AsyncSession = Depends(get_db),
                     user: User = Depends(get_current_user)):
    station = await _station(db, user, station_id, "admin")
    return {"success": True, "data": await _stats(db, station, days)}


@router.get("/stations/{station_id}/ai-summary")
async def ai_summary(station_id: str, days: int = Query(7, ge=1, le=90), db: AsyncSession = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """A plain-language read of the numbers. Only totals are sent to the AI: no names,
    phone numbers or photos."""
    station = await _station(db, user, station_id, "admin")
    s = await _stats(db, station, days)
    if not llm.is_configured():
        return {"success": True, "data": {"available": False, "text": None}}
    facts = {k: s[k] for k in ("days", "devices", "collected", "amount", "below_price", "average_minutes",
                               "devices_by_type", "returning_customers")}
    facts["busiest_hours"] = [h for h in sorted(s["busy_hours"], key=lambda h: -h["count"])[:3] if h["count"]]
    facts["overdue_devices"] = len(s["overdue"])
    try:
        text = await llm.text(
            "You advise the owner of a phone charging business in Nigeria. In under 120 words, plainly, "
            "say how it went, what stands out, and one or two things to do next. Amounts are naira. "
            "Hours are 24-hour Nigerian time. Use only the numbers given.",
            json.dumps(facts), tier=llm.DEEP, max_tokens=300)
    except Exception as e:  # noqa: BLE001
        logger.warning("[CHARGE] summary failed: %s", e)
        text = None
    return {"success": True, "data": {"available": True, "text": text or None}}
