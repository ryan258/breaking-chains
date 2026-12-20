"""Value records for model calls, shared by gateways, persistence and the application."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import (
    BaseModel,
    ConfigDict,
    NonNegativeFloat,
    NonNegativeInt,
    field_validator,
    model_validator,
)

from forge.domain.identifiers import CallId


class ModelRole(StrEnum):
    LEAD = "lead"
    RESEARCHER = "researcher"
    CONNECTION_FINDER = "connection_finder"
    SYNTHESIZER = "synthesizer"
    SKEPTIC = "skeptic"
    EXPERIMENT_DESIGNER = "experiment_designer"


class ModelUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt_tokens: NonNegativeInt = 0
    completion_tokens: NonNegativeInt = 0
    total_tokens: NonNegativeInt = 0
    cost: NonNegativeFloat | None = None
    # A request that timed out may still have run and billed remotely. Zero is a
    # measurement; this flag keeps unknown spend from reading as free.
    is_known: bool = True


class ModelReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: ModelRole
    model: str
    call_id: CallId | None = None
    started_at: datetime
    finished_at: datetime
    duration_ms: NonNegativeInt
    attempts: NonNegativeInt
    usage: ModelUsage
    prompt_contract_version: str
    # Reproducibility: which exact schema and application version produced this.
    output_schema_sha256: str | None = None
    app_version: str | None = None
    artifact_path: Path

    @field_validator("started_at", "finished_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("receipt timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def require_monotonic_time(self) -> ModelReceipt:
        if self.finished_at < self.started_at:
            raise ValueError("receipt finish cannot precede start")
        return self
