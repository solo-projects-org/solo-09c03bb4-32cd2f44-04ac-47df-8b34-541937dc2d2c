"""Pydantic request/response models for the capacity-retention API.

Decimals are accepted as exact decimal strings (JSON numbers also work) and
validated to fixed scales.  They are emitted as *strings* carrying the exact
stored value, e.g. ``"99.300000"`` and ``"0.993000000000"``: JSON numbers are
IEEE-754 doubles in most clients, which cannot represent a 12-decimal ratio or
a 6-decimal Ah capacity exactly.  A signed curve is an audit document, so its
values must round-trip without loss.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
)

JsonDecimal = Annotated[
    Decimal,
    PlainSerializer(
        lambda value: None if value is None else format(value, "f"),
        return_type=str | None,
        when_used="json",
    ),
]

# Identifiers are used as URL path segments for cells, so they must not
# contain '/'.  Certificate numbers are not in a path except after
# URL-encoding, but keep the same conservative alphabet.
PATH_IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
PATH_IDENTIFIER_DESCRIPTION = (
    "Identifier: 1-128 chars, starts with a letter or digit, may contain "
    "letters, digits, '.', '_', ':', '-'"
)

DIGEST_PATTERN = r"^[0-9a-f]{64}$"

TemperatureField = Field(
    gt=Decimal("-273.15"),
    le=Decimal(1000),
    max_digits=6,
    decimal_places=3,
    description="Cell temperature in degrees Celsius (matched to 3 dp)",
)
CRateField = Field(
    gt=Decimal(0),
    le=Decimal(100),
    max_digits=8,
    decimal_places=4,
    description="Discharge C-rate in 1/h (matched to 4 dp)",
)
CapacityField = Field(
    gt=Decimal(0),
    max_digits=12,
    decimal_places=6,
    description="Discharged capacity in Ah",
)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


class RecordWrite(BaseModel):
    """Payload for recording a discharge and for correcting one."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    cell_id: str = Field(
        pattern=PATH_IDENTIFIER_PATTERN, description=PATH_IDENTIFIER_DESCRIPTION
    )
    cycle_index: int = Field(ge=1, description="1-based cycle number within the cell")
    bench_id: str = Field(
        pattern=PATH_IDENTIFIER_PATTERN, description=PATH_IDENTIFIER_DESCRIPTION
    )
    started_at: AwareDatetime = Field(description="UTC discharge start (inclusive)")
    ended_at: AwareDatetime = Field(description="UTC discharge end (inclusive)")
    temperature_c: Decimal = TemperatureField
    c_rate: Decimal = CRateField
    capacity_ah: Decimal = CapacityField

    @field_validator("started_at", "ended_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return _to_utc(value)

    @field_validator("ended_at")
    @classmethod
    def _order(cls, value: datetime, info):
        started = info.data.get("started_at")
        if started is not None and value <= started:
            raise ValueError("ended_at must be later than started_at")
        return value


class RecordRevisionOut(BaseModel):
    record_id: int
    revision: int
    superseded_by: int | None
    is_current: bool
    created_at: datetime
    bench_id: str
    started_at: datetime
    ended_at: datetime
    temperature_c: JsonDecimal
    c_rate: JsonDecimal
    capacity_ah: JsonDecimal


class RecordOut(RecordRevisionOut):
    cell_id: str
    cycle_index: int


class RecordHistoryOut(BaseModel):
    cell_id: str
    cycle_index: int
    revisions: list[RecordRevisionOut]


class CertificateCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    certificate_no: str = Field(
        pattern=PATH_IDENTIFIER_PATTERN, description=PATH_IDENTIFIER_DESCRIPTION
    )
    bench_id: str = Field(
        pattern=PATH_IDENTIFIER_PATTERN, description=PATH_IDENTIFIER_DESCRIPTION
    )
    valid_from: AwareDatetime = Field(description="Validity start (UTC, inclusive)")
    valid_to: AwareDatetime = Field(description="Validity end (UTC, inclusive)")

    @field_validator("valid_from", "valid_to")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return _to_utc(value)

    @field_validator("valid_to")
    @classmethod
    def _order(cls, value: datetime, info):
        start = info.data.get("valid_from")
        if start is not None and value <= start:
            raise ValueError("valid_to must be later than valid_from")
        return value


class CertificateRevoke(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class CertificateOut(BaseModel):
    certificate_no: str
    bench_id: str
    valid_from: datetime
    valid_to: datetime
    issued_at: datetime
    revoked_at: datetime | None
    revocation_reason: str | None
    is_active: bool


class PreviewRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    temperature_c: Decimal = TemperatureField
    c_rate: Decimal = CRateField


class PreviewPoint(BaseModel):
    cycle_index: int
    record_id: int
    record_revision: int
    bench_id: str
    started_at: datetime
    ended_at: datetime
    capacity_ah: JsonDecimal
    certificate_no: str
    capacity_ratio: JsonDecimal
    is_baseline: bool


class ExcludedCycle(BaseModel):
    cycle_index: int
    record_id: int
    record_revision: int
    bench_id: str
    reason: Literal[
        "no_active_certificate",
        "certificate_does_not_cover_full_discharge",
        "certificate_revoked",
    ]
    detail: str


class CellBasis(BaseModel):
    cell_id: str
    baseline_cycle_index: int | None
    baseline_record_id: int | None
    basis_digest: str | None
    points: list[PreviewPoint]
    excluded_cycles: list[ExcludedCycle]


class PreviewOut(BaseModel):
    temperature_c: JsonDecimal
    c_rate: JsonDecimal
    cells: list[CellBasis]


class SignRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    cell_id: str = Field(
        pattern=PATH_IDENTIFIER_PATTERN, description=PATH_IDENTIFIER_DESCRIPTION
    )
    temperature_c: Decimal = TemperatureField
    c_rate: Decimal = CRateField
    expected_basis_digest: str = Field(
        pattern=DIGEST_PATTERN,
        description=(
            "basis_digest of the preview you reviewed. Signing fails with 409 "
            "if the qualifying cycles, a used record revision, or a used "
            "certificate changed since that preview."
        ),
    )


class BatchSignRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    temperature_c: Decimal = TemperatureField
    c_rate: Decimal = CRateField
    expected_basis_digest_by_cell: dict[str, str] = Field(
        description="Map of cell_id -> basis_digest from a preview"
    )


class CurvePoint(BaseModel):
    cycle_index: int
    record_id: int
    record_revision: int
    bench_id: str
    certificate_no: str
    capacity_ah: JsonDecimal
    capacity_ratio: JsonDecimal
    is_baseline: bool


class CurveIssue(BaseModel):
    type: Literal[
        "record_missing",
        "record_corrected",
        "certificate_missing",
        "certificate_revoked",
        "certificate_no_longer_covers",
        "basis_changed",
    ]
    cycle_index: int | None
    detail: str


class CurveValidity(BaseModel):
    is_current: bool
    basis_matches_current: bool
    current_basis_digest: str | None
    current_baseline_cycle_index: int | None
    issues: list[CurveIssue]


class CurveOut(BaseModel):
    version: int
    cell_id: str
    temperature_c: JsonDecimal
    c_rate: JsonDecimal
    baseline_cycle_index: int
    baseline_record_id: int
    basis_digest: str
    signed_at: datetime
    points: list[CurvePoint]
    validity: CurveValidity


class SignOut(CurveOut):
    created: bool


class BatchSignOut(BaseModel):
    curves: list[SignOut]


class CurveSummary(BaseModel):
    version: int
    cell_id: str
    temperature_c: JsonDecimal
    c_rate: JsonDecimal
    baseline_cycle_index: int
    basis_digest: str
    signed_at: datetime


class ErrorBody(BaseModel):
    code: str
    message: str
    detail: dict | None = None
