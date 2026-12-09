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


class IntegrityError(CoreError):
    """Managed content or an incomplete operation needs reconciliation."""


@dataclass(frozen=True)
class Actor:
    id: str
    collections: frozenset[str]
    can_save: bool = False
    can_manage_identity: bool = False
    can_use_hosted_vision: bool = False

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.id):
            raise ValueError("invalid actor ID")

    def require(self, collection: str, *, save: bool = False) -> None:
        if collection not in self.collections or (save and not self.can_save):
            raise CoreError("collection or operation not authorized")


LOCAL_OWNER = Actor("local-owner", frozenset({"reference"}), can_save=True, can_manage_identity=True, can_use_hosted_vision=True)


@dataclass(frozen=True)
class IntakeRequest:
    request_id: str
    collection: str
    admission: AdmissionPolicy
    input: DocumentPacket | AcquisitionRequest

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.request_id) or not _ID.fullmatch(self.collection):
            raise ValueError("invalid request or collection ID")
        if not isinstance(self.admission, AdmissionPolicy):
            raise ValueError("invalid admission policy")
        if not isinstance(self.input, (DocumentPacket, AcquisitionRequest)):
            raise ValueError("invalid intake input")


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
