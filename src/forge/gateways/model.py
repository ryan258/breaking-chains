"""Provider-neutral contracts for model calls."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    model_validator,
)

from forge.domain.identifiers import CallId, InvestigationId
from forge.domain.model_calls import ModelReceipt, ModelRole


class FailureKind(StrEnum):
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    NETWORK = "network"
    PROVIDER_ERROR = "provider_error"
    MALFORMED_OUTPUT = "malformed_output"
    INVALID_REQUEST = "invalid_request"
    CANCELLED = "cancelled"


class ModelMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: str
    content: str


class ModelRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    investigation_id: InvestigationId
    call_id: CallId
    role: ModelRole
    model: str = Field(min_length=1)
    messages: tuple[ModelMessage, ...] = Field(min_length=1)
    output_schema: dict[str, Any]
    output_schema_name: str = Field(min_length=1)
    max_output_tokens: PositiveInt
    prompt_contract_version: str = Field(min_length=1)


class ModelResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    output: dict[str, Any] | None = None
    failure_kind: FailureKind | None = None
    failure_message: str | None = None
    receipt: ModelReceipt

    @model_validator(mode="after")
    def require_consistent_outcome(self) -> ModelResult:
        if self.output is not None:
            if self.failure_kind is not None or self.failure_message is not None:
                raise ValueError("successful results cannot contain failure fields")
        elif self.failure_kind is None or not self.failure_message:
            raise ValueError("failed results require a kind and message")
        return self

    @property
    def is_success(self) -> bool:
        return self.failure_kind is None


class ModelGateway(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResult: ...
