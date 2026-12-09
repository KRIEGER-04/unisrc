"""Database-independent, typed discovery contract."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Callable, ClassVar, Literal, Protocol, TypeVar
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from docsrc.acquisition.network import clean_url
from docsrc.core.models import (
    AcquisitionRequest, AdmissionPolicy, DocumentMetadata, DocumentPacket, SourceIdentity,
)

Fetcher = Callable[[str, int, str], bytes]
Coverage = Literal["complete_window", "provider_window", "continuation"]


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleDefinition(Config):
    id: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
    collection: str = Field(default="reference", pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
    kind: str
    label: str = Field(default="", max_length=120)
    settings: dict[str, JsonValue] = Field(default_factory=dict, max_length=32)
    admission_default: AdmissionPolicy = AdmissionPolicy.STAGE
    interval_seconds: int = Field(default=3600, ge=300, le=604800)
    initial_mode: Literal["available", "from_now", "backfill"] = "from_now"
    backfill_days: int | None = Field(default=None, ge=1, le=90)

    @model_validator(mode="after")
    def initial_window(self) -> ScheduleDefinition:
        if (self.initial_mode == "backfill") != (self.backfill_days is not None):
            raise ValueError("backfill requires an explicit day count")
        if any(ord(c) < 32 for c in self.label):
            raise ValueError("invalid connector label")
        return self


@dataclass(frozen=True)
class PollLimits:
    items: int = 100
    requests: int = 24
    bytes: int = 16 * 1024 * 1024
    seconds: int = 600


@dataclass(frozen=True)
class PollContext:
    instance_id: str
    cursor: JsonValue
    started_at: datetime
    deadline: datetime
    begin: datetime
    end: datetime
    initial_mode: str
    admission_default: AdmissionPolicy
    limits: PollLimits
    fetch: Fetcher


@dataclass(frozen=True)
class Discovery:
    provider_item_id: str
    revision_key: str
    observed_at: datetime
    identity: SourceIdentity
    metadata: DocumentMetadata
    admission: AdmissionPolicy
    input: AcquisitionRequest | DocumentPacket
    change: Literal["upsert", "unavailable", "retracted"] = "upsert"

    def __post_init__(self) -> None:
        if not (self.provider_item_id and self.revision_key
                and len(self.provider_item_id.encode()) <= 2048
                and len(self.revision_key.encode()) <= 512
                and self.observed_at.utcoffset() is not None):
            raise ValueError("invalid discovery identity or time")
        if not isinstance(self.admission, AdmissionPolicy) or not isinstance(self.input, (AcquisitionRequest, DocumentPacket)):
            raise ValueError("invalid discovery input or admission")
        if isinstance(self.input, DocumentPacket) and (
            self.identity != self.input.identity or self.metadata != self.input.metadata
            or self.observed_at != self.input.provenance.observed_at
        ):
            raise ValueError("discovery does not match its document packet")


@dataclass(frozen=True)
class PollResult:
    items: tuple[Discovery, ...]
    next_cursor: JsonValue
    coverage: Coverage


C = TypeVar("C", bound=Config)


class SourceConnector(Protocol[C]):
    kind: ClassVar[str]
    label: ClassVar[str]
    contract_version: ClassVar[int]
    start_modes: ClassVar[tuple[str, ...]]

    @property
    def config_model(self) -> type[C]: ...
    def hosts(self, config: C) -> frozenset[str]: ...
    def poll(self, config: C, context: PollContext) -> PollResult: ...


def scoped_fetch(hosts: frozenset[str], get: Fetcher, limit: PollLimits,
                 until: float) -> Fetcher:
    requests = total = 0

    def request(url: str, size: int, host: str) -> bytes:
        nonlocal requests, total
        if (time.monotonic() > until or requests >= limit.requests or size <= 0
                or size > limit.bytes - total or host not in hosts
                or urlsplit(clean_url(url)).hostname != host):
            raise ValueError("connector budget or origin exceeded")
        requests += 1
        data = get(url, size, host)
        if not isinstance(data, bytes) or len(data) > size or time.monotonic() > until:
            raise ValueError("connector response budget exceeded")
        total += len(data)
        return data

    return request
