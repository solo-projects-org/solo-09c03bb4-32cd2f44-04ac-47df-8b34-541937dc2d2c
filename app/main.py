"""FastAPI application: discharge records, calibration certificates, curves."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from . import schemas
from .core import CellEvaluation, quantize_condition
from .db import get_session, init_db
from .models import Certificate, DischargeRecord, SignedCurve
from .schemas import PATH_IDENTIFIER_PATTERN
from .services import (
    ConflictError,
    NotFoundError,
    correct_record,
    create_certificate,
    create_record,
    latest_revision,
    revoke_certificate,
)
from .signing import build_preview, check_curve, sign_curve


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from .db import DATABASE_URL, _ensure_sqlite_directory

    _ensure_sqlite_directory(DATABASE_URL)
    init_db()
    yield


app = FastAPI(
    title="Cell capacity-retention curve service",
    version="1.0.0",
    description=(
        "Records discharge measurements per cell/cycle (with corrections), "
        "tracks bench calibration certificates (with revocation), and signs "
        "capacity-retention curves at a specified temperature and C-rate."
    ),
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


@app.exception_handler(ConflictError)
async def _conflict_handler(_request: Request, exc: ConflictError):
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"code": exc.code, "message": exc.message, "detail": exc.extra or None},
    )


@app.exception_handler(NotFoundError)
async def _not_found_handler(_request: Request, exc: NotFoundError):
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND,
        content={"code": "not_found", "message": exc.message, "detail": None},
    )


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _record_revision_out(record: DischargeRecord) -> schemas.RecordRevisionOut:
    return schemas.RecordRevisionOut(
        record_id=record.id,
        revision=record.revision,
        superseded_by=record.superseded_by,
        is_current=record.superseded_by is None,
        created_at=record.created_at,
        bench_id=record.bench_id,
        started_at=record.started_at,
        ended_at=record.ended_at,
        temperature_c=record.temperature_c,
        c_rate=record.c_rate,
        capacity_ah=record.capacity_ah,
    )


def _record_out(record: DischargeRecord) -> schemas.RecordOut:
    return schemas.RecordOut(
        cell_id=record.cell_id,
        cycle_index=record.cycle_index,
        **_record_revision_out(record).model_dump(),
    )


def _certificate_out(cert: Certificate) -> schemas.CertificateOut:
    return schemas.CertificateOut(
        certificate_no=cert.certificate_no,
        bench_id=cert.bench_id,
        valid_from=cert.valid_from,
        valid_to=cert.valid_to,
        issued_at=cert.issued_at,
        revoked_at=cert.revoked_at,
        revocation_reason=cert.revocation_reason,
        is_active=cert.is_active,
    )


def _cell_basis(evaluation: CellEvaluation) -> schemas.CellBasis:
    points = []
    for position, qualifying in enumerate(evaluation.qualifying):
        record = qualifying.record
        points.append(
            schemas.PreviewPoint(
                cycle_index=record.cycle_index,
                record_id=record.id,
                record_revision=record.revision,
                bench_id=record.bench_id,
                started_at=record.started_at,
                ended_at=record.ended_at,
                capacity_ah=record.capacity_ah,
                certificate_no=qualifying.certificate.certificate_no,
                capacity_ratio=evaluation.ratio_for(record.id),
                is_baseline=position == 0,
            )
        )
    baseline = evaluation.baseline
    return schemas.CellBasis(
        cell_id=evaluation.cell_id,
        baseline_cycle_index=baseline.record.cycle_index if baseline else None,
        baseline_record_id=baseline.record.id if baseline else None,
        basis_digest=evaluation.digest(),
        points=points,
        excluded_cycles=[
            schemas.ExcludedCycle(
                cycle_index=excluded.record.cycle_index,
                record_id=excluded.record.id,
                record_revision=excluded.record.revision,
                bench_id=excluded.record.bench_id,
                reason=excluded.reason,
                detail=excluded.detail,
            )
            for excluded in evaluation.excluded
        ],
    )


def _curve_out(curve: SignedCurve, session: Session) -> schemas.CurveOut:
    issues, basis_matches, digest, current_baseline = check_curve(session, curve)
    return schemas.CurveOut(
        version=curve.version,
        cell_id=curve.cell_id,
        temperature_c=curve.temperature_c,
        c_rate=curve.c_rate,
        baseline_cycle_index=curve.baseline_cycle_index,
        baseline_record_id=curve.baseline_record_id,
        basis_digest=curve.basis_digest,
        signed_at=curve.signed_at,
        points=[
            schemas.CurvePoint(
                cycle_index=point.cycle_index,
                record_id=point.record_id,
                record_revision=point.record_revision,
                bench_id=point.bench_id,
                certificate_no=point.certificate_no,
                capacity_ah=point.capacity_ah,
                capacity_ratio=point.capacity_ratio,
                is_baseline=point.is_baseline,
            )
            for point in curve.points
        ],
        validity=schemas.CurveValidity(
            is_current=basis_matches and not issues,
            basis_matches_current=basis_matches,
            current_basis_digest=digest,
            current_baseline_cycle_index=current_baseline,
            issues=[schemas.CurveIssue(**issue) for issue in issues],
        ),
    )


# ---------------------------------------------------------------------------
# Discharge records
# ---------------------------------------------------------------------------


@app.post(
    "/records",
    response_model=schemas.RecordOut,
    status_code=status.HTTP_201_CREATED,
    tags=["records"],
    summary="Record a discharge measurement (new cell/cycle)",
)
def post_record(
    payload: schemas.RecordWrite,
    session: Annotated[Session, Depends(get_session)],
):
    record = create_record(
        session,
        cell_id=payload.cell_id,
        cycle_index=payload.cycle_index,
        bench_id=payload.bench_id,
        started_at=payload.started_at,
        ended_at=payload.ended_at,
        temperature_c=payload.temperature_c,
        c_rate=payload.c_rate,
        capacity_ah=payload.capacity_ah,
    )
    session.commit()
    return _record_out(record)


@app.put(
    "/records/{cell_id}/cycles/{cycle_index}",
    response_model=schemas.RecordOut,
    tags=["records"],
    summary="Correct a cell cycle (append-only revision)",
)
def put_record(
    cell_id: Annotated[str, Path(pattern=PATH_IDENTIFIER_PATTERN)],
    cycle_index: Annotated[int, Path(ge=1)],
    payload: schemas.RecordWrite,
    session: Annotated[Session, Depends(get_session)],
):
    if payload.cell_id != cell_id or payload.cycle_index != cycle_index:
        raise ConflictError(
            "identifier_mismatch",
            "cell_id/cycle_index in the path must match the request body",
        )
    record = correct_record(
        session,
        cell_id=cell_id,
        cycle_index=cycle_index,
        bench_id=payload.bench_id,
        started_at=payload.started_at,
        ended_at=payload.ended_at,
        temperature_c=payload.temperature_c,
        c_rate=payload.c_rate,
        capacity_ah=payload.capacity_ah,
    )
    session.commit()
    return _record_out(record)


@app.get(
    "/records/{cell_id}/cycles/{cycle_index}",
    response_model=schemas.RecordHistoryOut,
    tags=["records"],
    summary="Full revision history of one cell cycle",
)
def get_record_history(
    cell_id: Annotated[str, Path(pattern=PATH_IDENTIFIER_PATTERN)],
    cycle_index: Annotated[int, Path(ge=1)],
    session: Annotated[Session, Depends(get_session)],
):
    if latest_revision(session, cell_id, cycle_index) is None:
        raise NotFoundError(
            f"cell {cell_id!r} cycle {cycle_index} has no discharge record"
        )
    stmt = (
        select(DischargeRecord)
        .where(
            DischargeRecord.cell_id == cell_id,
            DischargeRecord.cycle_index == cycle_index,
        )
        .order_by(DischargeRecord.revision)
    )
    revisions = list(session.scalars(stmt))
    return schemas.RecordHistoryOut(
        cell_id=cell_id,
        cycle_index=cycle_index,
        revisions=[_record_revision_out(r) for r in revisions],
    )


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------


@app.post(
    "/certificates",
    response_model=schemas.CertificateOut,
    status_code=status.HTTP_201_CREATED,
    tags=["certificates"],
    summary="Add a bench calibration certificate",
)
def post_certificate(
    payload: schemas.CertificateCreate,
    session: Annotated[Session, Depends(get_session)],
):
    cert = create_certificate(
        session,
        certificate_no=payload.certificate_no,
        bench_id=payload.bench_id,
        valid_from=payload.valid_from,
        valid_to=payload.valid_to,
    )
    session.commit()
    return _certificate_out(cert)


@app.post(
    "/certificates/{certificate_no}/revoke",
    response_model=schemas.CertificateOut,
    tags=["certificates"],
    summary="Revoke a certificate (records stay; coverage is lost)",
)
def post_revoke(
    certificate_no: Annotated[str, Path(pattern=PATH_IDENTIFIER_PATTERN)],
    payload: schemas.CertificateRevoke,
    session: Annotated[Session, Depends(get_session)],
):
    cert = revoke_certificate(session, certificate_no, payload.reason)
    session.commit()
    return _certificate_out(cert)


@app.get(
    "/certificates",
    response_model=list[schemas.CertificateOut],
    tags=["certificates"],
    summary="List certificates",
)
def list_certificates(
    session: Annotated[Session, Depends(get_session)],
    bench_id: Annotated[str | None, Query()] = None,
    include_revoked: Annotated[bool, Query()] = True,
):
    stmt = select(Certificate).order_by(Certificate.id)
    if bench_id is not None:
        stmt = stmt.where(Certificate.bench_id == bench_id)
    if not include_revoked:
        stmt = stmt.where(Certificate.revoked_at.is_(None))
    return [_certificate_out(c) for c in session.scalars(stmt)]


# ---------------------------------------------------------------------------
# Curves
# ---------------------------------------------------------------------------


@app.post(
    "/curves/preview",
    response_model=schemas.PreviewOut,
    tags=["curves"],
    summary="Compute the qualifying cycles and ratios at a condition",
)
def preview(
    payload: schemas.PreviewRequest, session: Annotated[Session, Depends(get_session)]
):
    temperature_c, c_rate, evaluations = build_preview(
        session, payload.temperature_c, payload.c_rate
    )
    return schemas.PreviewOut(
        temperature_c=temperature_c,
        c_rate=c_rate,
        cells=[_cell_basis(evaluation) for evaluation in evaluations],
    )


@app.post(
    "/curves/sign",
    response_model=schemas.SignOut,
    status_code=status.HTTP_201_CREATED,
    tags=["curves"],
    summary="Sign one cell's capacity-retention curve",
    responses={
        200: {
            "description": "The identical basis was already signed; no new "
            "version was created (idempotent re-sign)."
        }
    },
)
def sign(
    payload: schemas.SignRequest,
    response: Response,
    session: Annotated[Session, Depends(get_session)],
):
    temperature_c, c_rate = quantize_condition(payload.temperature_c, payload.c_rate)
    curve, created = sign_curve(
        session,
        cell_id=payload.cell_id,
        temperature_c=temperature_c,
        c_rate=c_rate,
        expected_basis_digest=payload.expected_basis_digest,
    )
    session.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return schemas.SignOut(created=created, **_curve_out(curve, session).model_dump())


@app.post(
    "/curves/sign-batch",
    response_model=schemas.BatchSignOut,
    status_code=status.HTTP_201_CREATED,
    tags=["curves"],
    summary="Sign several cells atomically (any stale basis aborts all)",
    responses={
        200: {
            "description": "Every basis in the batch was already signed; no new "
            "version was created."
        }
    },
)
def sign_batch(
    payload: schemas.BatchSignRequest,
    response: Response,
    session: Annotated[Session, Depends(get_session)],
):
    temperature_c, c_rate = quantize_condition(payload.temperature_c, payload.c_rate)
    if not payload.expected_basis_digest_by_cell:
        raise ConflictError("empty_batch", "no cells to sign")
    created_curves: list[schemas.SignOut] = []
    for cell_id in sorted(payload.expected_basis_digest_by_cell):
        digest = payload.expected_basis_digest_by_cell[cell_id]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ConflictError(
                "invalid_digest", f"invalid basis digest for cell {cell_id!r}"
            )
        curve, created = sign_curve(
            session,
            cell_id=cell_id,
            temperature_c=temperature_c,
            c_rate=c_rate,
            expected_basis_digest=digest,
        )
        created_curves.append(
            schemas.SignOut(created=created, **_curve_out(curve, session).model_dump())
        )
    session.commit()
    if not any(curve.created for curve in created_curves):
        response.status_code = status.HTTP_200_OK
    return schemas.BatchSignOut(curves=created_curves)


@app.get(
    "/curves",
    response_model=list[schemas.CurveSummary],
    tags=["curves"],
    summary="List signed curves",
)
def list_curves(
    session: Annotated[Session, Depends(get_session)],
    cell_id: Annotated[str | None, Query()] = None,
):
    stmt = select(SignedCurve).order_by(SignedCurve.version)
    if cell_id is not None:
        stmt = stmt.where(SignedCurve.cell_id == cell_id)
    return [
        schemas.CurveSummary(
            version=curve.version,
            cell_id=curve.cell_id,
            temperature_c=curve.temperature_c,
            c_rate=curve.c_rate,
            baseline_cycle_index=curve.baseline_cycle_index,
            basis_digest=curve.basis_digest,
            signed_at=curve.signed_at,
        )
        for curve in session.scalars(stmt)
    ]


@app.get(
    "/curves/{version}",
    response_model=schemas.CurveOut,
    tags=["curves"],
    summary="Retrieve a signed curve and its full basis by version",
)
def get_curve(version: int, session: Annotated[Session, Depends(get_session)]):
    curve = session.scalars(
        select(SignedCurve)
        .where(SignedCurve.version == version)
        .options(selectinload(SignedCurve.points))
    ).first()
    if curve is None:
        raise NotFoundError(f"curve version {version} does not exist")
    return _curve_out(curve, session)


@app.get("/health", tags=["ops"], summary="Liveness probe")
def health():
    return {"status": "ok"}
