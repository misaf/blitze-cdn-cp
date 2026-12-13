"""Hourly counters and the cursors committed with them."""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from blitzecdn.core.persistence.tables import Base, UtcDateTime


class TrafficHourRow(Base):
    __tablename__ = "traffic_hours"
    __table_args__ = (
        Index("ix_traffic_hours_hour_hostname_edge", "hour", "hostname", "edge"),
        CheckConstraint(
            "requests > 0 AND bytes_sent >= 0 AND body_bytes_sent >= 0",
            name="traffic_hours_counters_check",
        ),
    )

    edge: Mapped[str] = mapped_column(primary_key=True)
    hostname: Mapped[str] = mapped_column(primary_key=True)
    hour: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    requests: Mapped[int] = mapped_column()
    bytes_sent: Mapped[int] = mapped_column()
    body_bytes_sent: Mapped[int] = mapped_column()
    websocket_sessions: Mapped[int] = mapped_column(server_default="0")
    websocket_upstream_bytes: Mapped[int] = mapped_column(server_default="0")
    websocket_downstream_bytes: Mapped[int] = mapped_column(server_default="0")
    #: Requests by response status class; hours collected before status
    #: classes were counted hold zero in all five.
    status_1xx: Mapped[int] = mapped_column(server_default="0")
    status_2xx: Mapped[int] = mapped_column(server_default="0")
    status_3xx: Mapped[int] = mapped_column(server_default="0")
    status_4xx: Mapped[int] = mapped_column(server_default="0")
    status_5xx: Mapped[int] = mapped_column(server_default="0")


class TrafficCacheHourRow(Base):
    """One cache outcome's share of a ``traffic_hours`` row, written with it."""

    __tablename__ = "traffic_cache_hours"
    __table_args__ = (
        CheckConstraint(
            "requests > 0 AND bytes_sent >= 0",
            name="traffic_cache_hours_counters_check",
        ),
        CheckConstraint(
            "outcome IN ('HIT', 'STALE', 'UPDATING', 'REVALIDATED', "
            "'MISS', 'EXPIRED', 'BYPASS', 'NONE')",
            name="traffic_cache_hours_outcome_check",
        ),
        ForeignKeyConstraint(
            ["edge", "hostname", "hour"],
            ["traffic_hours.edge", "traffic_hours.hostname", "traffic_hours.hour"],
            ondelete="CASCADE",
        ),
    )

    edge: Mapped[str] = mapped_column(primary_key=True)
    hostname: Mapped[str] = mapped_column(primary_key=True)
    hour: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    outcome: Mapped[str] = mapped_column(primary_key=True)
    requests: Mapped[int] = mapped_column()
    bytes_sent: Mapped[int] = mapped_column()


class TrafficPathHourRow(Base):
    """A busy path's lower-bound share of a ``traffic_hours`` row.

    At most the configured number of paths is kept per row: the busiest.
    """

    __tablename__ = "traffic_path_hours"
    __table_args__ = (
        CheckConstraint(
            "requests > 0 AND bytes_sent >= 0",
            name="traffic_path_hours_counters_check",
        ),
        ForeignKeyConstraint(
            ["edge", "hostname", "hour"],
            ["traffic_hours.edge", "traffic_hours.hostname", "traffic_hours.hour"],
            ondelete="CASCADE",
        ),
        Index("ix_traffic_path_hours_hostname_hour", "hostname", "hour"),
    )

    edge: Mapped[str] = mapped_column(primary_key=True)
    hostname: Mapped[str] = mapped_column(primary_key=True)
    hour: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    path: Mapped[str] = mapped_column(primary_key=True)
    requests: Mapped[int] = mapped_column()
    bytes_sent: Mapped[int] = mapped_column()


class TrafficCursorRow(Base):
    __tablename__ = "traffic_cursors"
    __table_args__ = (
        CheckConstraint("offset > 0", name="traffic_cursors_offset_check"),
    )

    edge: Mapped[str] = mapped_column(primary_key=True)
    stream_id: Mapped[str] = mapped_column(primary_key=True)
    offset: Mapped[int] = mapped_column()
    anchor: Mapped[str] = mapped_column()
    latest_hour: Mapped[datetime] = mapped_column(UtcDateTime)


class TrafficRetentionRow(Base):
    __tablename__ = "traffic_retention"
    __table_args__ = (CheckConstraint("id = 1", name="traffic_retention_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    cutoff: Mapped[datetime] = mapped_column(UtcDateTime)


class TrafficCollectionRow(Base):
    __tablename__ = "traffic_collections"

    edge: Mapped[str] = mapped_column(primary_key=True)
    attempt_id: Mapped[str] = mapped_column()
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_caught_up_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    pending: Mapped[bool | None] = mapped_column()
    last_error: Mapped[str | None] = mapped_column()
