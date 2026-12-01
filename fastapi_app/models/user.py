from sqlalchemy import String, Boolean, DateTime, JSON, Float, Integer, Text, event, insert
from sqlalchemy.orm import Mapped, mapped_column
from models.base import Base, gen_uuid
from models.wallet import Wallet
from datetime import datetime
from utils.time_utils import utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=gen_uuid)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(50), default="tenant")

    position: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_estates: Mapped[list] = mapped_column(JSON, default=list)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)

    email_verification_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_reset_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_reset_expire: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    password_reset_otp_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_reset_otp_expire: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    profile_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_image_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    business_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    business_type_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    specialization: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cac_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    gov_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    certification: Mapped[str | None] = mapped_column(String(255), nullable=True)
    business_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    portfolio: Mapped[list] = mapped_column(JSON, default=list)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    rating: Mapped[float] = mapped_column(Float, default=0.0)
    review_count: Mapped[int] = mapped_column(Integer, default=0)
    location_city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    location_state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    op_hours_start: Mapped[str] = mapped_column(String(20), default="9:00 AM")
    op_hours_end: Mapped[str] = mapped_column(String(20), default="6:00 PM")
    is_verified_pro: Mapped[bool] = mapped_column(Boolean, default=False)
    manager: Mapped[str | None] = mapped_column(String(36), nullable=True)

    agreement_signed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    agreement_typed_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    agreement_signature_image: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    # Set by self-service account deletion (Apple/Play requirement). The row
    # is kept and anonymized rather than removed — financial/legal records
    # elsewhere (transactions, signed tenancy agreements) reference this id
    # and must survive the account's deletion for accounting/dispute purposes.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


@event.listens_for(User, "after_insert")
def _create_wallet(mapper, connection, user: User) -> None:
    """Every user has a wallet. Done here, in the same transaction as the user,
    so no sign-up or onboarding path can forget it. Don't create one by hand."""
    connection.execute(insert(Wallet.__table__).values(
        id=gen_uuid(), user_id=user.id, balance=0, currency="NGN"))
