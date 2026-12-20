"""
Cached NWS zone boundaries.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ZoneShape(Base):
    """
    The boundary of one NWS zone, cached so zone-based alerts can be outlined.

    Zones are shared across alerts and locations and change rarely (the NWS
    serves them with about a week of cache lifetime), so each is fetched once
    and refreshed only when stale. A null geometry records that the zone has no
    shape, so it isn't asked for again on every cycle.
    """

    __tablename__ = "zone_shapes"

    zone_key: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        comment='Zone "type/ID", e.g. forecast/MNZ060',
    )
    geometry: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="GeoJSON boundary; null if the zone has none"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    @property
    def fetched_at_utc(self) -> datetime:
        """fetched_at as an aware UTC datetime (SQLite reads it back naive)."""
        if self.fetched_at.tzinfo is None:
            return self.fetched_at.replace(tzinfo=UTC)
        return self.fetched_at

    def __repr__(self):
        return f"<ZoneShape(zone_key={self.zone_key})>"
