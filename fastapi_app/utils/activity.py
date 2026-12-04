"""Write to the station diary. A failure here is logged and swallowed: keeping the
diary must never undo or block the thing that actually happened."""
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from models.activity import StationActivity

logger = logging.getLogger("bamihost")


async def record(db: AsyncSession, station_id: str, actor, action: str, summary: str, ref_id: str | None = None) -> None:
    try:
        # Its own session on the same database, so the caller's objects are left alone.
        async with AsyncSession(db.bind) as own:
            own.add(StationActivity(station_id=station_id, actor_id=getattr(actor, "id", None),
                                    actor_name=getattr(actor, "name", None), action=action,
                                    summary=summary[:500], ref_id=ref_id))
            await own.commit()
    except Exception as e:  # noqa: BLE001
        logger.error("[ACTIVITY] could not record %s: %s", action, e)
