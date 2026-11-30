"""Core evaluation logic: condition matching, certificate coverage, basis digest."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    CRATE_SCALE,
    RATIO_SCALE,
    TEMPERATURE_SCALE,
    Certificate,
    DischargeRecord,
)


def canonical_decimal(value: Decimal, scale: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_EVEN)


def quantize_ratio(value: Decimal) -> Decimal:
    return canonical_decimal(value, RATIO_SCALE)


def quantize_condition(
    temperature_c: Decimal, c_rate: Decimal
) -> tuple[Decimal, Decimal]:
    return (
        canonical_decimal(temperature_c, TEMPERATURE_SCALE),
        canonical_decimal(c_rate, CRATE_SCALE),
    )


def _covers(cert: Certificate, record: DischargeRecord) -> bool:
    # Both endpoints are inclusive: a discharge starting exactly at
    # valid_from and/or ending exactly at valid_to is covered.
    return cert.valid_from <= record.started_at and record.ended_at <= cert.valid_to


@dataclass(frozen=True)
class CertificateSelection:
    certificate: Certificate | None
    reason: str | None
    detail: str


def select_certificate(
    record: DischargeRecord, certificates: list[Certificate]
) -> CertificateSelection:
    """Pick the certificate covering the whole discharge.

    Exactly one certificate number is reported per cycle.  When several active
    certificates cover the same discharge (overlapping validity windows), the
    earliest-issued one is cited, with the row id as a deterministic
    tie-break.  This keeps an existing basis stable when a supplementary
    certificate is filed later; a revocation of the cited certificate is
    still surfaced separately by the validity check.
    """

    bench_certs = [c for c in certificates if c.bench_id == record.bench_id]
    active = [c for c in bench_certs if c.is_active and _covers(c, record)]
    if active:
        chosen = min(active, key=lambda c: (c.issued_at, c.id))
        return CertificateSelection(chosen, None, "covered by an active certificate")

    revoked_covering = [
        c for c in bench_certs if not c.is_active and _covers(c, record)
    ]
    if revoked_covering:
        numbers = ", ".join(sorted(c.certificate_no for c in revoked_covering))
        return CertificateSelection(
            None,
            "certificate_revoked",
            f"the certificate(s) covering the discharge were revoked: {numbers}",
        )

    if not any(c.is_active for c in bench_certs):
        return CertificateSelection(
            None,
            "no_active_certificate",
            f"bench {record.bench_id!r} has no active certificate",
        )
    return CertificateSelection(
        None,
        "certificate_does_not_cover_full_discharge",
        f"no single active certificate for bench {record.bench_id!r} covers the "
        f"whole discharge [{record.started_at.isoformat()}, {record.ended_at.isoformat()}]",
    )


@dataclass
class QualifyingCycle:
    record: DischargeRecord
    certificate: Certificate


@dataclass
class ExcludedCycle:
    record: DischargeRecord
    reason: str
    detail: str


@dataclass
class CellEvaluation:
    cell_id: str
    temperature_c: Decimal
    c_rate: Decimal
    qualifying: list[QualifyingCycle] = field(default_factory=list)
    excluded: list[ExcludedCycle] = field(default_factory=list)

    @property
    def baseline(self) -> QualifyingCycle | None:
        return self.qualifying[0] if self.qualifying else None

    def ratio_for(self, record_id: int) -> Decimal | None:
        baseline = self.baseline
        if baseline is None:
            return None
        for q in self.qualifying:
            if q.record.id == record_id:
                return quantize_ratio(
                    q.record.capacity_ah / baseline.record.capacity_ah
                )
        return None

    def digest(self) -> str | None:
        """SHA-256 over the exact basis (record revisions + certificate numbers)."""

        if not self.qualifying:
            return None
        cycles = [
            {
                "cycle_index": q.record.cycle_index,
                "record_id": q.record.id,
                "revision": q.record.revision,
                "bench_id": q.record.bench_id,
                "certificate_no": q.certificate.certificate_no,
                "certificate_valid_from": q.certificate.valid_from.isoformat(),
                "certificate_valid_to": q.certificate.valid_to.isoformat(),
                "capacity_ah": format(q.record.capacity_ah, "f"),
                "started_at": q.record.started_at.isoformat(),
                "ended_at": q.record.ended_at.isoformat(),
            }
            for q in self.qualifying
        ]
        payload = {
            "cell_id": self.cell_id,
            "temperature_c": format(self.temperature_c, "f"),
            "c_rate": format(self.c_rate, "f"),
            "cycles": cycles,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


def load_certificates(session: Session) -> list[Certificate]:
    return list(session.scalars(select(Certificate).order_by(Certificate.id)))


def current_records(
    session: Session,
    temperature_c: Decimal,
    c_rate: Decimal,
    cell_id: str | None = None,
) -> list[DischargeRecord]:
    """Current (non-superseded) records matching the requested condition."""

    t, c = quantize_condition(temperature_c, c_rate)
    stmt = select(DischargeRecord).where(
        DischargeRecord.superseded_by.is_(None),
        DischargeRecord.temperature_c == t,
        DischargeRecord.c_rate == c,
    )
    if cell_id is not None:
        stmt = stmt.where(DischargeRecord.cell_id == cell_id)
    stmt = stmt.order_by(DischargeRecord.cell_id, DischargeRecord.cycle_index)
    return list(session.scalars(stmt))


def evaluate_cell(
    cell_records: list[DischargeRecord],
    certificates: list[Certificate],
    temperature_c: Decimal,
    c_rate: Decimal,
    cell_id: str,
) -> CellEvaluation:
    evaluation = CellEvaluation(
        cell_id=cell_id, temperature_c=temperature_c, c_rate=c_rate
    )
    for record in sorted(cell_records, key=lambda r: r.cycle_index):
        selection = select_certificate(record, certificates)
        if selection.certificate is not None:
            evaluation.qualifying.append(
                QualifyingCycle(record=record, certificate=selection.certificate)
            )
        else:
            evaluation.excluded.append(
                ExcludedCycle(
                    record,
                    selection.reason or "no_active_certificate",
                    selection.detail,
                )
            )
    return evaluation


def evaluate_condition(
    session: Session,
    temperature_c: Decimal,
    c_rate: Decimal,
    cell_id: str | None = None,
) -> dict[str, CellEvaluation]:
    """Evaluate every requested cell with a current record at the condition."""

    records = current_records(session, temperature_c, c_rate, cell_id=cell_id)
    certificates = load_certificates(session)
    per_cell: dict[str, list[DischargeRecord]] = {}
    for record in records:
        per_cell.setdefault(record.cell_id, []).append(record)
    return {
        current_cell: evaluate_cell(
            cell_records, certificates, temperature_c, c_rate, current_cell
        )
        for current_cell, cell_records in sorted(per_cell.items())
    }


def evaluate_cell_now(
    session: Session, cell_id: str, temperature_c: Decimal, c_rate: Decimal
) -> CellEvaluation:
    """Re-evaluate one cell against current database state."""

    records = current_records(session, temperature_c, c_rate, cell_id=cell_id)
    certificates = load_certificates(session)
    return evaluate_cell(records, certificates, temperature_c, c_rate, cell_id)
