"""Core evaluation logic: condition matching, certificate coverage, basis digest."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from collections import defaultdict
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

# Certificate lookups are chunked so a large batch never exceeds SQLite's
# bound-parameter limit.
_CERT_BENCH_CHUNK = 500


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
    """Pick the certificate covering the whole discharge (reference form).

    Exactly one certificate number is reported per cycle.  When several active
    certificates cover the same discharge (overlapping validity windows), the
    earliest-issued one is cited, with the row id as a deterministic
    tie-break.  This keeps an existing basis stable when a supplementary
    certificate is filed later; a revocation of the cited certificate is
    still surfaced separately by the validity check.

    This linear scan is the correctness reference; batch preview resolves the
    same rule through ``_select_for_bench`` in O((R + C) log C).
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
        qualifying = self.qualifying_by_id().get(record_id)
        if qualifying is None:
            return None
        return quantize_ratio(
            qualifying.record.capacity_ah / baseline.record.capacity_ah
        )

    def qualifying_by_id(self) -> dict[int, QualifyingCycle]:
        cached = getattr(self, "_qualifying_by_id", None)
        if cached is None or len(cached) != len(self.qualifying):
            cached = {q.record.id: q for q in self.qualifying}
            self._qualifying_by_id = cached
        return cached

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


def load_certificates_for_benches(
    session: Session, bench_ids: set[str] | list[str]
) -> list[Certificate]:
    """Load only certificates belonging to the benches in this batch.

    Preview used to load every certificate in the database and then rescan that
    list for every discharge, so unrelated benches cost time on every request.
    The query is chunked to stay under SQLite's bound-parameter limit.
    """

    ordered = sorted(set(bench_ids))
    certificates: list[Certificate] = []
    for start in range(0, len(ordered), _CERT_BENCH_CHUNK):
        chunk = ordered[start : start + _CERT_BENCH_CHUNK]
        certificates.extend(
            session.scalars(
                select(Certificate)
                .where(Certificate.bench_id.in_(chunk))
                .order_by(Certificate.id)
            )
        )
    return certificates


class _FenwickMin:
    """Prefix minimum over a Fenwick tree (1-based positions)."""

    __slots__ = ("size", "tree")

    def __init__(self, size: int):
        self.size = size
        self.tree: list[tuple | None] = [None] * (size + 1)

    def update(self, position: int, key: tuple) -> None:
        tree = self.tree
        size = self.size
        while position <= size:
            current = tree[position]
            if current is None or key < current:
                tree[position] = key
            position += position & -position

    def query(self, position: int) -> tuple | None:
        best = None
        tree = self.tree
        while position > 0:
            current = tree[position]
            if current is not None and (best is None or current < best):
                best = current
            position -= position & -position
        return best


class _FenwickCounts:
    """Multiset of positions supporting prefix counts and order statistics.

    ``select(k)`` returns the smallest position whose prefix count is at least
    ``k``.  Used to jump straight to the next non-empty validity bucket, so
    reporting revoked certificates costs O(log C) per reported bucket rather
    than walking empty coordinate space.
    """

    __slots__ = ("size", "total", "tree")

    def __init__(self, size: int):
        self.size = size
        self.tree = [0] * (size + 1)
        self.total = 0

    def add(self, position: int) -> None:
        self.total += 1
        tree = self.tree
        size = self.size
        while position <= size:
            tree[position] += 1
            position += position & -position

    def prefix(self, position: int) -> int:
        total = 0
        tree = self.tree
        while position > 0:
            total += tree[position]
            position -= position & -position
        return total

    def select(self, rank: int) -> int:
        position = 0
        step = 1 << (self.size.bit_length() - 1)
        tree = self.tree
        size = self.size
        while step:
            nxt = position + step
            if nxt <= size and tree[nxt] < rank:
                position = nxt
                rank -= tree[nxt]
            step >>= 1
        return position + 1


def _select_for_bench(
    records: list[DischargeRecord], certificates: list[Certificate]
) -> dict[int, CertificateSelection]:
    """Resolve one certificate decision per discharge on a single bench.

    Active coverage is a 2-D dominance query "valid_from <= started_at and
    valid_to >= ended_at": sweep the discharges by start time, inserting each
    active certificate once into a Fenwick tree keyed by descending valid_to and
    holding the minimum (issued_at, id).  Each selection is therefore
    O(log C).  Revoked certificates are only inspected for discharges with no
    active cover, using a count Fenwick tree that jumps between non-empty
    valid_to buckets; the numbers listed in the diagnostic are the only
    per-report cost.  Overall O((R + C + K) log C) for this bench.
    """

    active = [cert for cert in certificates if cert.is_active]
    revoked = [cert for cert in certificates if not cert.is_active]
    any_active = bool(active)
    selections: dict[int, CertificateSelection] = {}

    if active and records:
        active.sort(key=lambda cert: (cert.valid_from, cert.id))
        valid_to_values = sorted({cert.valid_to for cert in active})
        count = len(valid_to_values)
        tree = _FenwickMin(count)
        by_id = {cert.id: cert for cert in active}
        cursor = 0
        for record in sorted(records, key=lambda rec: (rec.started_at, rec.id)):
            while (
                cursor < len(active)
                and active[cursor].valid_from <= record.started_at
            ):
                cert = active[cursor]
                cursor += 1
                # Position is reversed: the largest valid_to maps to 1.
                position = count - bisect_left(valid_to_values, cert.valid_to)
                tree.update(position, (cert.issued_at, cert.id))
            first_covering = bisect_left(valid_to_values, record.ended_at)
            if first_covering == count:
                continue
            best = tree.query(count - first_covering)
            if best is not None:
                selections[record.id] = CertificateSelection(
                    by_id[best[1]], None, "covered by an active certificate"
                )

    pending = [record for record in records if record.id not in selections]
    revoked_covering: dict[int, list[Certificate]] = {}
    if revoked and pending:
        revoked.sort(key=lambda cert: (cert.valid_from, cert.id))
        valid_to_values = sorted({cert.valid_to for cert in revoked})
        count = len(valid_to_values)
        # Bucket 1..count corresponds to ascending valid_to; bucket contents
        # are certificates sharing that exact valid_to.
        buckets: list[list[Certificate]] = [[] for _ in range(count + 1)]
        counts = _FenwickCounts(count)
        cursor = 0
        for record in sorted(pending, key=lambda rec: (rec.started_at, rec.id)):
            while (
                cursor < len(revoked)
                and revoked[cursor].valid_from <= record.started_at
            ):
                cert = revoked[cursor]
                cursor += 1
                position = bisect_left(valid_to_values, cert.valid_to) + 1
                buckets[position].append(cert)
                counts.add(position)
            # Everything inserted with valid_to < ended_at is disqualified.
            rank = counts.prefix(bisect_left(valid_to_values, record.ended_at))
            found: list[Certificate] = []
            while rank < counts.total:
                position = counts.select(rank + 1)
                found.extend(buckets[position])
                rank += len(buckets[position])
            if found:
                revoked_covering[record.id] = found

    for record in pending:
        found = revoked_covering.get(record.id)
        if found:
            numbers = ", ".join(sorted(cert.certificate_no for cert in found))
            selections[record.id] = CertificateSelection(
                None,
                "certificate_revoked",
                f"the certificate(s) covering the discharge were revoked: {numbers}",
            )
        elif not any_active:
            selections[record.id] = CertificateSelection(
                None,
                "no_active_certificate",
                f"bench {record.bench_id!r} has no active certificate",
            )
        else:
            selections[record.id] = CertificateSelection(
                None,
                "certificate_does_not_cover_full_discharge",
                f"no single active certificate for bench {record.bench_id!r} covers "
                f"the whole discharge [{record.started_at.isoformat()}, {record.ended_at.isoformat()}]",
            )
    return selections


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
    selections: dict[int, CertificateSelection],
    temperature_c: Decimal,
    c_rate: Decimal,
    cell_id: str,
) -> CellEvaluation:
    evaluation = CellEvaluation(
        cell_id=cell_id, temperature_c=temperature_c, c_rate=c_rate
    )
    for record in sorted(cell_records, key=lambda r: r.cycle_index):
        selection = selections[record.id]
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


def select_certificates_for_records(
    records: list[DischargeRecord],
    certificates_by_bench: dict[str, list[Certificate]],
) -> dict[int, CertificateSelection]:
    """Resolve certificate selection for a batch, one sweep per bench."""

    records_by_bench: dict[str, list[DischargeRecord]] = defaultdict(list)
    for record in records:
        records_by_bench[record.bench_id].append(record)
    selections: dict[int, CertificateSelection] = {}
    for bench_id, bench_records in records_by_bench.items():
        selections.update(
            _select_for_bench(
                bench_records, certificates_by_bench.get(bench_id, [])
            )
        )
    return selections


def group_certificates_by_bench(
    certificates: list[Certificate],
) -> dict[str, list[Certificate]]:
    grouped: dict[str, list[Certificate]] = defaultdict(list)
    for certificate in certificates:
        grouped[certificate.bench_id].append(certificate)
    return grouped


def evaluate_condition(
    session: Session,
    temperature_c: Decimal,
    c_rate: Decimal,
    cell_id: str | None = None,
) -> dict[str, CellEvaluation]:
    """Evaluate every requested cell with a current record at the condition.

    Only certificates for benches that actually appear in this batch are read;
    each bench is then resolved with a single sweep rather than rescanning all
    certificates per discharge.
    """

    records = current_records(session, temperature_c, c_rate, cell_id=cell_id)
    certificates = group_certificates_by_bench(
        load_certificates_for_benches(session, {record.bench_id for record in records})
    )
    selections = select_certificates_for_records(records, certificates)
    per_cell: dict[str, list[DischargeRecord]] = {}
    for record in records:
        per_cell.setdefault(record.cell_id, []).append(record)
    return {
        current_cell: evaluate_cell(
            cell_records, selections, temperature_c, c_rate, current_cell
        )
        # Evaluation order matters for the digest, not for display only:
        # cells are reported sorted by id, as before.
        for current_cell, cell_records in sorted(per_cell.items())
    }


def evaluate_cell_now(
    session: Session, cell_id: str, temperature_c: Decimal, c_rate: Decimal
) -> CellEvaluation:
    """Re-evaluate one cell against current database state."""

    records = current_records(session, temperature_c, c_rate, cell_id=cell_id)
    certificates = group_certificates_by_bench(
        load_certificates_for_benches(session, {record.bench_id for record in records})
    )
    selections = select_certificates_for_records(records, certificates)
    return evaluate_cell(records, selections, temperature_c, c_rate, cell_id)
