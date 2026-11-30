"""Preview, signing and post-signing validity checks."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .core import (
    CellEvaluation,
    evaluate_cell_now,
    evaluate_condition,
    quantize_condition,
    select_certificate,
)
from .db import read_snapshot
from .models import (
    Certificate,
    DischargeRecord,
    SignedCurve,
    SignedCurvePoint,
)
from .services import ConflictError, next_curve_version

# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


def build_preview(
    session: Session,
    temperature_c: Decimal,
    c_rate: Decimal,
) -> tuple[Decimal, Decimal, list[CellEvaluation]]:
    """Evaluate every cell for one condition against a single snapshot.

    All discharge and certificate reads happen inside ``read_snapshot``; the
    evaluations returned here were fully materialised before the transaction
    ended, so records can be filed or corrected (and certificates supplied or
    revoked) concurrently without half of one batch seeing a newer state than
    the rest.  The caller therefore receives a coherent, signable basis from
    one committed snapshot.
    """

    t, c = quantize_condition(temperature_c, c_rate)
    with read_snapshot(session):
        evaluations = evaluate_condition(session, t, c)
        result = [evaluations[key] for key in sorted(evaluations)]
    return t, c, result


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def _qualifying_summary(evaluation: CellEvaluation) -> list[dict]:
    return [
        {
            "cycle_index": q.record.cycle_index,
            "record_id": q.record.id,
            "record_revision": q.record.revision,
            "certificate_no": q.certificate.certificate_no,
        }
        for q in evaluation.qualifying
    ]


def _excluded_summary(evaluation: CellEvaluation) -> list[dict]:
    return [
        {
            "cycle_index": e.record.cycle_index,
            "record_id": e.record.id,
            "record_revision": e.record.revision,
            "reason": e.reason,
            "detail": e.detail,
        }
        for e in evaluation.excluded
    ]


def sign_curve(
    session: Session,
    *,
    cell_id: str,
    temperature_c: Decimal,
    c_rate: Decimal,
    expected_basis_digest: str,
) -> tuple[SignedCurve, bool]:
    """Sign the current basis, refusing if the reviewed basis has moved.

    Returns ``(curve, created)``.  The caller must have reviewed a preview
    whose digest equals ``expected_basis_digest``; any change to the
    qualifying list, a used record revision, or a used certificate since then
    produces a 409 and the caller must preview again.
    """

    t, c = quantize_condition(temperature_c, c_rate)
    evaluation = evaluate_cell_now(session, cell_id, t, c)
    if evaluation.baseline is None:
        raise ConflictError(
            "no_qualifying_cycles",
            f"cell {cell_id!r} has no qualifying cycle at "
            f"{format(t, 'f')} C / {format(c, 'f')} C-rate",
            excluded=_excluded_summary(evaluation),
        )

    current_digest = evaluation.digest()
    assert current_digest is not None
    if expected_basis_digest != current_digest:
        # The caller's digest came from a preview we did not retain, so we can
        # only report what qualifies right now, not what the review saw.
        raise ConflictError(
            "basis_changed",
            "the qualifying cycle list or its basis changed since the preview; "
            "re-run the preview and sign again",
            expected_basis_digest=expected_basis_digest,
            current_basis_digest=current_digest,
            current_baseline_cycle_index=evaluation.baseline.record.cycle_index,
            current_qualifying=_qualifying_summary(evaluation),
            current_excluded=_excluded_summary(evaluation),
        )

    existing = session.scalars(
        select(SignedCurve).where(
            SignedCurve.cell_id == cell_id,
            SignedCurve.temperature_c == t,
            SignedCurve.c_rate == c,
            SignedCurve.basis_digest == current_digest,
        )
    ).first()
    if existing is not None:
        return existing, False

    version = next_curve_version(session)
    curve = SignedCurve(
        version=version,
        cell_id=cell_id,
        temperature_c=t,
        c_rate=c,
        baseline_cycle_index=evaluation.baseline.record.cycle_index,
        baseline_record_id=evaluation.baseline.record.id,
        basis_digest=current_digest,
    )
    session.add(curve)
    session.flush()

    for sequence, qualifying in enumerate(evaluation.qualifying):
        record = qualifying.record
        curve.points.append(
            SignedCurvePoint(
                sequence=sequence,
                cell_id=cell_id,
                cycle_index=record.cycle_index,
                record_id=record.id,
                record_revision=record.revision,
                bench_id=record.bench_id,
                certificate_no=qualifying.certificate.certificate_no,
                capacity_ah=record.capacity_ah,
                capacity_ratio=evaluation.ratio_for(record.id),
                is_baseline=sequence == 0,
            )
        )
    try:
        session.flush()
    except IntegrityError as exc:  # pragma: no cover - concurrent signer
        raise ConflictError(
            "version_conflict", "another curve was signed concurrently; retry"
        ) from exc
    return curve, True


# ---------------------------------------------------------------------------
# Validity of a signed curve against current state
# ---------------------------------------------------------------------------


def _digest_mismatch_issues(
    session: Session,
    curve: SignedCurve,
    current: CellEvaluation,
) -> list[dict]:
    """Describe how a signed curve's basis differs from current state.

    Walks the stored points in order: a correction of a used cycle changes the
    record id, a revoked cited certificate removes the cycle from the
    qualifying list, and so on.  Used when the caller did not supply a preview
    digest to compare against.
    """

    issues: list[dict] = []
    stored = {point.cycle_index: point for point in curve.points}
    current_cycles = {q.record.cycle_index: q for q in current.qualifying}

    for cycle_index, point in sorted(stored.items()):
        if cycle_index not in current_cycles:
            record = session.get(DischargeRecord, point.record_id)
            if record is not None and record.superseded_by is not None:
                detail = (
                    f"signed revision {point.record_revision} of record "
                    f"id {point.record_id} was superseded"
                )
            else:
                detail = "cycle no longer qualifies at this condition"
            issues.append(
                {"type": "basis_changed", "cycle_index": cycle_index, "detail": detail}
            )
            continue
        qualifying = current_cycles[cycle_index]
        if qualifying.record.id != point.record_id:
            issues.append(
                {
                    "type": "basis_changed",
                    "cycle_index": cycle_index,
                    "detail": (
                        f"current revision is record id {qualifying.record.id} "
                        f"(rev {qualifying.record.revision}); the signed basis used "
                        f"record id {point.record_id} (rev {point.record_revision})"
                    ),
                }
            )
        if qualifying.certificate.certificate_no != point.certificate_no:
            issues.append(
                {
                    "type": "basis_changed",
                    "cycle_index": cycle_index,
                    "detail": (
                        f"cited certificate changed from {point.certificate_no} "
                        f"to {qualifying.certificate.certificate_no}"
                    ),
                }
            )

    for cycle_index in sorted(set(current_cycles) - set(stored)):
        issues.append(
            {
                "type": "basis_changed",
                "cycle_index": cycle_index,
                "detail": "cycle now qualifies but was not in the signed basis",
            }
        )

    if current.baseline is None:
        issues.append(
            {
                "type": "basis_changed",
                "cycle_index": None,
                "detail": "no cycle qualifies at this condition any more",
            }
        )
    elif current.baseline.record.cycle_index != curve.baseline_cycle_index:
        issues.append(
            {
                "type": "basis_changed",
                "cycle_index": current.baseline.record.cycle_index,
                "detail": (
                    f"baseline cycle changed from {curve.baseline_cycle_index} "
                    f"to {current.baseline.record.cycle_index}"
                ),
            }
        )
    if not issues:
        issues.append(
            {
                "type": "basis_changed",
                "cycle_index": None,
                "detail": "current basis digest differs from the signed digest",
            }
        )
    return issues


def check_curve(
    session: Session, curve: SignedCurve
) -> tuple[list[dict], bool, str | None, int | None]:
    """Re-check one signed curve against current records and certificates.

    Returns ``(issues, basis_matches, current_digest, current_baseline_cycle)``.
    """

    issues: list[dict] = []
    for point in curve.points:
        record = session.get(DischargeRecord, point.record_id)
        if record is None:
            issues.append(
                {
                    "type": "record_missing",
                    "cycle_index": point.cycle_index,
                    "detail": f"record id {point.record_id} no longer exists",
                }
            )
            continue
        if record.cell_id != curve.cell_id or record.cycle_index != point.cycle_index:
            issues.append(
                {
                    "type": "record_missing",
                    "cycle_index": point.cycle_index,
                    "detail": (
                        f"record id {point.record_id} now belongs to "
                        f"{record.cell_id!r} cycle {record.cycle_index}"
                    ),
                }
            )
            continue
        if record.superseded_by is not None or record.revision != point.record_revision:
            issues.append(
                {
                    "type": "record_corrected",
                    "cycle_index": point.cycle_index,
                    "detail": (
                        f"signed revision {point.record_revision} of record "
                        f"id {point.record_id} has been superseded"
                    ),
                }
            )
            continue

        stored_cert = session.scalars(
            select(Certificate).where(
                Certificate.certificate_no == point.certificate_no
            )
        ).first()
        if stored_cert is None:
            issues.append(
                {
                    "type": "certificate_missing",
                    "cycle_index": point.cycle_index,
                    "detail": f"certificate {point.certificate_no!r} no longer exists",
                }
            )
            continue
        if not stored_cert.is_active:
            issues.append(
                {
                    "type": "certificate_revoked",
                    "cycle_index": point.cycle_index,
                    "detail": (
                        f"certificate {point.certificate_no!r} was revoked"
                        + (
                            f": {stored_cert.revocation_reason}"
                            if stored_cert.revocation_reason
                            else ""
                        )
                    ),
                }
            )
            continue

        bench_certs = list(
            session.scalars(
                select(Certificate).where(Certificate.bench_id == record.bench_id)
            )
        )
        selection = select_certificate(record, bench_certs)
        if selection.certificate is None:
            issues.append(
                {
                    "type": "certificate_no_longer_covers",
                    "cycle_index": point.cycle_index,
                    "detail": selection.detail,
                }
            )
        elif selection.certificate.certificate_no != point.certificate_no:
            issues.append(
                {
                    "type": "basis_changed",
                    "cycle_index": point.cycle_index,
                    "detail": (
                        f"an earlier active certificate "
                        f"({selection.certificate.certificate_no}) now covers the "
                        f"discharge instead of {point.certificate_no}"
                    ),
                }
            )

    current = evaluate_cell_now(
        session, curve.cell_id, curve.temperature_c, curve.c_rate
    )
    current_digest = current.digest()
    current_baseline = current.baseline.record.cycle_index if current.baseline else None
    basis_matches = current_digest is not None and current_digest == curve.basis_digest

    if not basis_matches:
        explained = {(issue["cycle_index"], issue["type"]) for issue in issues}
        for issue in _digest_mismatch_issues(session, curve, current):
            if (issue["cycle_index"], issue["type"]) not in explained:
                issues.append(issue)
                explained.add((issue["cycle_index"], issue["type"]))
    return issues, basis_matches, current_digest, current_baseline
