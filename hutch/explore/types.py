"""Explorer vocabulary: what the engine adapter shows and accepts, and what the core keeps.

The adapter observes and acts inside one browser session for one role. It never decides scope or
whether a write may run; a held request is resolved by the authority, the core only asks. Raw URLs,
query values, bodies and input values stay on the adapter's side: the core sees templates, digests
and opaque handles.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import NewType, Protocol

Role = NewType("Role", str)
ElementRef = NewType("ElementRef", str)
StateKey = NewType("StateKey", str)
RequestId = NewType("RequestId", str)
InputHandle = NewType("InputHandle", str)
RouteRef = NewType("RouteRef", str)


class Disposition(Enum):
    ALLOW = "allow"
    DENY = "deny"
    HUMAN_REVIEW = "human_review"


class RequestClass(Enum):
    SAFE_WRITE = "safe_write"
    CREATE_OWN = "create_own"
    UPDATE_OWN = "update_own"
    DESTRUCTIVE = "destructive"
    SESSION_KILLING = "session_killing"
    UNKNOWN = "unknown"


class CellStatus(Enum):
    UNTESTED = "untested"
    FIRED = "fired"
    HELD = "held"
    BLOCKED_DESTRUCTIVE = "blocked_destructive"
    HIDDEN = "hidden"
    COVERED_BY_TEMPLATE = "covered_by_template"
    FAILED = "failed"


@dataclass(frozen=True)
class Element:
    ref: ElementRef
    role: str
    name_template: str
    css_path: str
    listeners: tuple[str, ...] | None = None
    hidden: bool = False
    disabled: bool = False
    input_type: str | None = None
    constraints: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Form:
    ref: ElementRef
    method: str
    action_template: str
    fields: tuple[ElementRef, ...]


@dataclass(frozen=True)
class SurfaceSnapshot:
    origin: str
    url_template: str
    url_digest: str
    elements: tuple[Element, ...]
    forms: tuple[Form, ...] = ()
    dialog_open: bool = False
    routes: tuple[RouteRef, ...] = ()
    facts: Mapping[str, str] = field(default_factory=dict)
    canaries_seen: tuple[InputHandle, ...] = ()


@dataclass(frozen=True)
class Click:
    element: ElementRef


@dataclass(frozen=True)
class Fill:
    element: ElementRef
    value: InputHandle


@dataclass(frozen=True)
class Navigate:
    route: RouteRef


ExplorerAction = Click | Fill | Navigate


@dataclass(frozen=True)
class ObservedRequest:
    id: RequestId
    method: str
    origin: str
    url_template: str
    url_digest: str
    status: int | None
    param_names: tuple[str, ...] = ()
    body_keys: tuple[str, ...] = ()
    auth_kind: str | None = None
    operation: str | None = None


@dataclass(frozen=True)
class HeldRequest:
    id: RequestId
    method: str
    origin: str
    url_template: str
    url_digest: str
    body_keys: tuple[str, ...] = ()
    operation: str | None = None
    trigger: ElementRef | None = None
    confirm_text: str | None = None


@dataclass(frozen=True)
class ActionOutcome:
    action: ExplorerAction
    ok: bool
    navigated: bool
    requests: tuple[ObservedRequest, ...] = ()
    held: tuple[RequestId, ...] = ()
    dialog: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class RequestOutcome:
    id: RequestId
    asked: Disposition
    applied: Disposition
    reason: str = ""


@dataclass(frozen=True)
class Checkpoint:
    token: str
    state: StateKey


class InputResolver(Protocol):
    async def resolve(self, handle: InputHandle) -> str: ...


class ExplorerAdapter(Protocol):
    role: Role

    async def observe_surface(self) -> SurfaceSnapshot: ...

    async def perform(self, action: ExplorerAction) -> ActionOutcome: ...

    async def pending_requests(self) -> tuple[HeldRequest, ...]: ...

    async def resolve_request(
        self, request_id: RequestId, disposition: Disposition, *, proposed_class: RequestClass = RequestClass.UNKNOWN
    ) -> RequestOutcome: ...

    async def checkpoint(self) -> Checkpoint: ...

    async def restore(self, checkpoint: Checkpoint) -> SurfaceSnapshot: ...


@dataclass(frozen=True)
class CoverageCell:
    element_template: str
    state: StateKey
    role: Role


@dataclass
class CellResult:
    status: CellStatus = CellStatus.UNTESTED
    request_ids: tuple[RequestId, ...] = ()
    verdict: str | None = None


@dataclass(frozen=True)
class Edge:
    src: StateKey
    action: ExplorerAction
    dst: StateKey
    requests: tuple[RequestId, ...] = ()
    state_changing: bool = False


@dataclass(frozen=True)
class CanaryFlow:
    handle: InputHandle
    source: CoverageCell
    seen_in: str
    seen_as: Role
