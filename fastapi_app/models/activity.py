from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, gen_uuid
from utils.time_utils import utcnow


class StationActivity(Base):
    """Append-only diary of what happens at a car wash or charging station."""
    __tablename__ = "station_activity"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=gen_uuid)
    station_id: Mapped[str] = mapped_column(String(36), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    summary: Mapped[str] = mapped_column(Text)
    ref_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
