"""Request bodies. Strict types so `"true"` is not quietly accepted as a boolean."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from app.domain.identifiers import DATASET_PATTERN
from app.domain.models import MEANINGS, TYPES


def _meaning(v: str) -> str:
    if v not in MEANINGS:
        raise ValueError(f"unknown meaning '{v}'")
    return v


def _type(v: str) -> str:
    if v not in TYPES:
        raise ValueError(f"unknown type '{v}'; use one of {', '.join(TYPES)}")
    return v


Meaning = Annotated[StrictStr, AfterValidator(_meaning)]
ColumnType = Annotated[StrictStr, AfterValidator(_type)]
Confidence = Annotated[float, Field(ge=0, le=1, strict=True)]


class ColumnIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_name: Annotated[StrictStr, Field(min_length=1, max_length=200)]
    meaning: Meaning
    type: ColumnType
    format: StrictStr | None = None
    can_be_empty: StrictBool
    part_of_id: StrictBool
    empty_values: list[StrictStr] = Field(default_factory=list)
    confidence: Confidence | None = None


class SuggestionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tenant_id: StrictStr | None = None
    dataset: Annotated[StrictStr, AfterValidator(lambda v: _dataset(v))]
    columns: Annotated[list[ColumnIn], Field(min_length=1)]


def _dataset(v: str) -> str:
    if not DATASET_PATTERN.fullmatch(v):
        raise ValueError("dataset must match ^[a-z][a-z0-9_]{0,62}$")
    return v


class ColumnOverrideIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_name: StrictStr
    meaning: Meaning | None = None
    type: ColumnType | None = None
    format: StrictStr | None = None
    can_be_empty: StrictBool | None = None
    part_of_id: StrictBool | None = None
    empty_values: list[StrictStr] | None = None

    def given(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class ApprovalIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    approved_by: StrictStr | None = None
    columns: list[ColumnOverrideIn] = Field(default_factory=list)


class BuildIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: StrictInt


class JoinSideIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dataset: StrictStr
    column: Meaning
    version: StrictInt | None = None


class JoinIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    left: JoinSideIn
    right: JoinSideIn
