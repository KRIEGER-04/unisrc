"""Trusted application commands and transport-independent results."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
import re

from .models import AcquisitionRequest, AdmissionPolicy, DocumentPacket

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")


class CoreError(RuntimeError):
    """An operation could not safely complete."""


class Conflict(CoreError):
    """The request conflicts with existing durable state."""


class WriterActive(Conflict):
    """The installation writer lock is held by another process."""


class IntegrityError(CoreError):
    """Managed content or an incomplete operation needs reconciliation."""


@dataclass(frozen=True)
class Actor:
    id: str
    collections: frozenset[str]
    can_save: bool = False
    can_manage_identity: bool = False
    can_use_hosted_vision: bool = False
    can_stage: bool = False
    can_review: bool = False
    can_delete: bool = False

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.id):
            raise ValueError("invalid actor ID")

    def require(self, collection: str, *, save: bool = False) -> None:
        if collection not in self.collections or (save and not self.can_save):
            raise CoreError("collection or operation not authorized")


LOCAL_OWNER = Actor("local-owner", frozenset({"reference"}), can_save=True, can_manage_identity=True, can_use_hosted_vision=True,
                    can_stage=True, can_review=True, can_delete=True)


@dataclass(frozen=True)
class IntakeRequest:
    request_id: str
    collection: str
    admission: AdmissionPolicy
    input: DocumentPacket | AcquisitionRequest
    resave_of: str | None = None

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.request_id) or not _ID.fullmatch(self.collection):
            raise ValueError("invalid request or collection ID")
        if not isinstance(self.admission, AdmissionPolicy):
            raise ValueError("invalid admission policy")
        if not isinstance(self.input, (DocumentPacket, AcquisitionRequest)):
            raise ValueError("invalid intake input")
        if self.resave_of is not None and (not re.fullmatch(r"[0-9a-f]{32}",self.resave_of) or self.admission != AdmissionPolicy.AUTO_SAVE):
            raise ValueError("explicit re-save requires a deleted source ID and Save admission")


@dataclass(frozen=True)
class Receipt:
    request_id: str
    status: Literal["saved", "duplicate"]
    source_id: str
    version_id: str
    markdown_path: str
    markdown_sha256: str


@dataclass(frozen=True)
class MultiReceipt:
    request_id: str
    status: Literal["saved", "duplicate"]
    items: tuple[Receipt, ...]



@dataclass(frozen=True)
class StageReceipt:
    request_id: str
    candidate_id: str
    status: Literal["staged", "filtered", "promoting", "promoted", "discarding", "discarded"]
    revision: int
    retrieval: str


@dataclass(frozen=True)
class ReviewCommand:
    request_id: str
    candidate_id: str
    expected_revision: int
    action: Literal["acquire", "refresh", "promote", "filter", "restore", "discard"]
    allow_hosted_vision: bool = False

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.request_id) or not re.fullmatch(r"[0-9a-f]{32}", self.candidate_id):
            raise ValueError("invalid review request or candidate ID")
        if type(self.expected_revision) is not int or self.expected_revision < 1:
            raise ValueError("invalid expected review revision")
        if self.action not in {"acquire", "refresh", "promote", "filter", "restore", "discard"}:
            raise ValueError("invalid review action")
        if type(self.allow_hosted_vision) is not bool or (self.allow_hosted_vision and self.action != "acquire"):
            raise ValueError("hosted vision approval is only for acquisition")
