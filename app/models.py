"""SQLAlchemy ORM models.

The database stores an append-only revision history for discharge records and
a create/revoke history for calibration certificates.  "Current state" is
derived from the latest revision / certificate status, so signed curves can
record exactly which document revisions and certificates they relied on.

Decimals are stored as canonical fixed-scale text.  SQLite's NUMERIC affinity
would store them as binary floats and silently lose the low digits of a
12-decimal-place capacity ratio; text keeps every stored value exact and makes
condition matching deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetime stored as naive UTC (SQLite has no tz)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("datetime must be timezone-aware")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class DecimalText(TypeDecorator):
    """Exact decimal stored as a canonical string with a fixed scale."""

    impl = String
    cache_ok = True

    def __init__(self, scale: int, *args, **kwargs):
        self.scale = scale
        super().__init__(*args, **kwargs)

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(String(64))

    @staticmethod
    def canonical(value: Decimal, scale: int) -> str:
        from decimal import ROUND_HALF_EVEN

        return format(
            value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_EVEN), "f"
        )

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return self.canonical(Decimal(value), self.scale)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return Decimal(value)


TEMPERATURE_SCALE = 3
CRATE_SCALE = 4
CAPACITY_SCALE = 6
RATIO_SCALE = 12


def temperature_column(nullable: bool = False):
    return mapped_column(DecimalText(TEMPERATURE_SCALE), nullable=nullable)


class Base(DeclarativeBase):
    pass


class DischargeRecord(Base):
    """A discharge measurement revision.

    Rows are immutable: a correction inserts a new row with ``revision``
    incremented and the previous row's ``superseded_by`` pointing at it.
    ``(cell_id, cycle_index, revision)`` is unique.
    """

    __tablename__ = "discharge_records"
    __table_args__ = (
        UniqueConstraint("cell_id", "cycle_index", "revision", name="uq_record_rev"),
        Index("ix_record_cell_cycle", "cell_id", "cycle_index"),
        Index("ix_record_condition", "temperature_c", "c_rate"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cell_id: Mapped[str] = mapped_column(String(64), nullable=False)
    cycle_index: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)

    bench_id: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    ended_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    temperature_c: Mapped[Decimal] = temperature_column()
    c_rate: Mapped[Decimal] = mapped_column(DecimalText(CRATE_SCALE), nullable=False)
    capacity_ah: Mapped[Decimal] = mapped_column(
        DecimalText(CAPACITY_SCALE), nullable=False
    )

    superseded_by: Mapped[int | None] = mapped_column(
        ForeignKey("discharge_records.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow
    )

    @property
    def is_current(self) -> bool:
        return self.superseded_by is None


class Certificate(Base):
    """A calibration certificate for one bench, valid over a UTC interval.

    Certificates are never hard-deleted.  ``revoked_at`` set means the
    certificate is no longer usable; a re-issue is a new certificate number.
    """

    __tablename__ = "certificates"
    __table_args__ = (Index("ix_cert_bench", "bench_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    certificate_no: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True
    )
    bench_id: Mapped[str] = mapped_column(String(64), nullable=False)
    valid_from: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    valid_to: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow
    )
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


class SignedCurve(Base):
    """A signed capacity-retention curve.

    ``version`` is globally unique and monotonically increasing across all
    cells, so a curve and all of its basis can be retrieved by version alone.
    """

    __tablename__ = "signed_curves"
    __table_args__ = (UniqueConstraint("cell_id", "version", name="uq_curve_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    cell_id: Mapped[str] = mapped_column(String(64), nullable=False)
    temperature_c: Mapped[Decimal] = temperature_column()
    c_rate: Mapped[Decimal] = mapped_column(DecimalText(CRATE_SCALE), nullable=False)
    baseline_cycle_index: Mapped[int] = mapped_column(Integer, nullable=False)
    baseline_record_id: Mapped[int] = mapped_column(Integer, nullable=False)
    signed_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utcnow
    )
    basis_digest: Mapped[str] = mapped_column(String(64), nullable=False)

    points: Mapped[list[SignedCurvePoint]] = relationship(
        back_populates="curve",
        cascade="all, delete-orphan",
        order_by="SignedCurvePoint.sequence",
    )


class SignedCurvePoint(Base):
    """One qualifying cycle captured in a signed curve."""

    __tablename__ = "signed_curve_points"
    __table_args__ = (
        UniqueConstraint("curve_id", "cycle_index", name="uq_point_cycle"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    curve_id: Mapped[int] = mapped_column(
        ForeignKey("signed_curves.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    cell_id: Mapped[str] = mapped_column(String(64), nullable=False)
    cycle_index: Mapped[int] = mapped_column(Integer, nullable=False)
    bench_id: Mapped[str] = mapped_column(String(64), nullable=False)
    record_id: Mapped[int] = mapped_column(Integer, nullable=False)
    record_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    certificate_no: Mapped[str] = mapped_column(String(128), nullable=False)
    capacity_ah: Mapped[Decimal] = mapped_column(
        DecimalText(CAPACITY_SCALE), nullable=False
    )
    capacity_ratio: Mapped[Decimal | None] = mapped_column(
        DecimalText(RATIO_SCALE), nullable=True
    )
    is_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    curve: Mapped[SignedCurve] = relationship(back_populates="points")
