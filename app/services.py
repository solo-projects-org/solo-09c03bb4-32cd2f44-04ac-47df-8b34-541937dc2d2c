"""Append-only record revision and certificate services."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .core import canonical_decimal
from .models import (
    CAPACITY_SCALE,
    CRATE_SCALE,
    TEMPERATURE_SCALE,
    Certificate,
    DischargeRecord,
    SignedCurve,
    utcnow,
)


class ConflictError(Exception):
    """Request conflicts with current state (maps to HTTP 409)."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


class NotFoundError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _canonical_record_fields(
    bench_id: str,
    started_at: datetime,
    ended_at: datetime,
    temperature_c: Decimal,
    c_rate: Decimal,
    capacity_ah: Decimal,
) -> dict:
    return {
        "bench_id": bench_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "temperature_c": canonical_decimal(temperature_c, TEMPERATURE_SCALE),
        "c_rate": canonical_decimal(c_rate, CRATE_SCALE),
        "capacity_ah": canonical_decimal(capacity_ah, CAPACITY_SCALE),
    }


def latest_revision(
    session: Session, cell_id: str, cycle_index: int
) -> DischargeRecord | None:
    stmt = (
        select(DischargeRecord)
        .where(
            DischargeRecord.cell_id == cell_id,
            DischargeRecord.cycle_index == cycle_index,
        )
        .order_by(DischargeRecord.revision.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def create_record(
    session: Session,
    *,
    cell_id: str,
    cycle_index: int,
    bench_id: str,
    started_at: datetime,
    ended_at: datetime,
    temperature_c: Decimal,
    c_rate: Decimal,
    capacity_ah: Decimal,
) -> DischargeRecord:
    existing = latest_revision(session, cell_id, cycle_index)
    if existing is not None:
        raise ConflictError(
            "cycle_already_recorded",
            f"cell {cell_id!r} cycle {cycle_index} already has revision "
            f"{existing.revision}; correct it with "
            f"PUT /records/{cell_id}/cycles/{cycle_index}",
            current_record_id=existing.id,
            current_revision=existing.revision,
        )

    record = DischargeRecord(
        cell_id=cell_id,
        cycle_index=cycle_index,
        revision=1,
        **_canonical_record_fields(
            bench_id, started_at, ended_at, temperature_c, c_rate, capacity_ah
        ),
    )
    session.add(record)
    session.flush()
    return record


def correct_record(
    session: Session,
    *,
    cell_id: str,
    cycle_index: int,
    bench_id: str,
    started_at: datetime,
    ended_at: datetime,
    temperature_c: Decimal,
    c_rate: Decimal,
    capacity_ah: Decimal,
) -> DischargeRecord:
    current = latest_revision(session, cell_id, cycle_index)
    if current is None:
        raise NotFoundError(
            f"cell {cell_id!r} cycle {cycle_index} has no discharge record"
        )
    if current.superseded_by is not None:
        raise ConflictError(
            "inconsistent_history",
            f"latest revision {current.revision} is already superseded",
        )

    values = _canonical_record_fields(
        bench_id, started_at, ended_at, temperature_c, c_rate, capacity_ah
    )
    if all(getattr(current, key) == value for key, value in values.items()):
        raise ConflictError(
            "correction_identical",
            "the correction is identical to the current revision; nothing to write",
            current_record_id=current.id,
            current_revision=current.revision,
        )

    new_record = DischargeRecord(
        cell_id=cell_id,
        cycle_index=cycle_index,
        revision=current.revision + 1,
        **values,
    )
    session.add(new_record)
    session.flush()
    current.superseded_by = new_record.id
    session.flush()
    return new_record


def create_certificate(
    session: Session,
    *,
    certificate_no: str,
    bench_id: str,
    valid_from: datetime,
    valid_to: datetime,
) -> Certificate:
    existing = session.scalars(
        select(Certificate).where(Certificate.certificate_no == certificate_no)
    ).first()
    if existing is not None:
        raise ConflictError(
            "certificate_exists",
            f"certificate {certificate_no!r} already exists",
            revoked_at=existing.revoked_at.isoformat() if existing.revoked_at else None,
        )
    cert = Certificate(
        certificate_no=certificate_no,
        bench_id=bench_id,
        valid_from=valid_from,
        valid_to=valid_to,
    )
    session.add(cert)
    session.flush()
    return cert


def revoke_certificate(
    session: Session, certificate_no: str, reason: str
) -> Certificate:
    cert = session.scalars(
        select(Certificate).where(Certificate.certificate_no == certificate_no)
    ).first()
    if cert is None:
        raise NotFoundError(f"certificate {certificate_no!r} does not exist")
    if cert.revoked_at is not None:
        raise ConflictError(
            "certificate_already_revoked",
            f"certificate {certificate_no!r} was already revoked",
            revoked_at=cert.revoked_at.isoformat(),
        )
    cert.revoked_at = utcnow()
    cert.revocation_reason = reason
    session.flush()
    return cert


def next_curve_version(session: Session) -> int:
    return (session.scalar(select(func.max(SignedCurve.version))) or 0) + 1
