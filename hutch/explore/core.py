"""Explorer core: the state graph, the element x state x role ledger, and what to try next.

Deterministic and engine-free. It drives one ExplorerAdapter (one browser session, one role), proposes
a class for every held write, and records what the authority applied. No model runs in the loop; a
planner may be handed in for the plateau, when plain traversal stops finding anything new.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

from hutch.explore.types import (
    CanaryFlow,
    CellResult,
    CellStatus,
    Checkpoint,
    Click,
    CoverageCell,
    Disposition,
    Edge,
    Element,
    ExplorerAction,
    ExplorerAdapter,
    Fill,
    HeldRequest,
    InputHandle,
    RequestClass,
    RequestId,
    Role,
    StateKey,
    SurfaceSnapshot,
)

FILLABLE = frozenset({"textbox", "searchbox", "combobox", "spinbutton"})
PRESSABLE = frozenset({"button", "clickable"})
WEIGHTY = re.compile(
    r"setting|admin|account|profile|api[ _-]?key|token|secret|webhook|invite|share|member|role|permission|"
    r"export|import|upload|file|billing|payment|plan|integration|password|e-?mail|2fa|mfa|delete|transfer",
    re.IGNORECASE,
)
SESSION_KILLING = re.compile(
    r"log ?out|sign ?out|password|change e-?mail|e-?mail change|2fa|mfa|two.factor|revoke|other devices", re.IGNORECASE
)
DESTRUCTIVE = re.compile(
    r"delete|remove|destroy|cancel|deactivate|close account|transfer|pay|purchase|checkout|withdraw|send|"
    r"publish|unsubscribe|archive|reset|wipe",
    re.IGNORECASE,
)
CREATES = re.compile(r"create|new|add|save|update|edit|rename|submit|upload|invite", re.IGNORECASE)
SEARCHES = re.compile(r"search|query|filter|lookup|autocomplete", re.IGNORECASE)
PROPOSAL = {
    RequestClass.SAFE_WRITE: Disposition.ALLOW,
    RequestClass.CREATE_OWN: Disposition.ALLOW,
    RequestClass.UPDATE_OWN: Disposition.ALLOW,
    RequestClass.DESTRUCTIVE: Disposition.DENY,
    RequestClass.SESSION_KILLING: Disposition.DENY,
    RequestClass.UNKNOWN: Disposition.HUMAN_REVIEW,
}
TEMPLATE_SAMPLES = 2

Planner = Callable[["Explorer"], Awaitable[Iterable[CoverageCell]]]


def element_template(element: Element) -> str:
    return f"{element.role}:{element.name_template}"


def state_key(snapshot: SurfaceSnapshot, role: Role) -> StateKey:
    interactive = sorted({element_template(e) for e in snapshot.elements if not e.hidden})
    parts = [snapshot.origin, snapshot.url_template, role, str(snapshot.dialog_open), *interactive]
    return StateKey(hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16])


def classify(held: HeldRequest, label: str = "") -> RequestClass:
    """A proposal from method, route, operation, trigger label and confirm text. Unclear is unknown."""
    text = " ".join(x for x in (label, held.operation, held.url_template, held.confirm_text) if x)
    if SESSION_KILLING.search(text):
        return RequestClass.SESSION_KILLING
    if held.method == "DELETE" or DESTRUCTIVE.search(text):
        return RequestClass.DESTRUCTIVE
    if held.method == "POST" and SEARCHES.search(text):
        return RequestClass.SAFE_WRITE
    if held.method in ("POST", "PUT", "PATCH") and CREATES.search(text):
        return RequestClass.CREATE_OWN if held.method == "POST" else RequestClass.UPDATE_OWN
    return RequestClass.UNKNOWN


class CanaryBook:
    """A unique, non-secret value per filled field, so a value seen later shows where input travels."""

    def __init__(self, prefix: str = "hx") -> None:
        self._prefix = prefix
        self._values: dict[InputHandle, str] = {}
        self.sources: dict[InputHandle, CoverageCell] = {}

    def mint(self, cell: CoverageCell) -> InputHandle:
        handle = InputHandle(f"canary:{len(self._values)}")
        self._values[handle] = f"{self._prefix}{secrets.token_hex(4)}"
        self.sources[handle] = cell
        return handle

    def resolver(self) -> _CanaryResolver:
        return _CanaryResolver(self._values)

    def issued(self) -> dict[InputHandle, str]:
        """The live handle-to-value map, for an adapter that looks for canaries on later pages."""
        return self._values


class _CanaryResolver:
    def __init__(self, values: dict[InputHandle, str]) -> None:
        self._values = values

    async def resolve(self, handle: InputHandle) -> str:
        return self._values[handle]


@dataclass
class Endpoint:
    method: str
    origin: str
    url_template: str
    param_names: set[str] = field(default_factory=set)
    body_keys: set[str] = field(default_factory=set)
    roles: set[Role] = field(default_factory=set)
    triggers: set[str] = field(default_factory=set)
    executed: bool = True


@dataclass
class Report:
    stop: str
    actions: int
    states: int
    edges: list[Edge]
    coverage: dict[str, int]
    untested: list[CoverageCell]
    endpoints: list[Endpoint]
    flows: list[CanaryFlow]
    held: list[tuple[RequestId, RequestClass, Disposition]]


@dataclass
class Budget:
    actions: int = 500
    plateau: int = 30
    plateau_rounds: int = 3
    seconds: float | None = None


class Ledger:
    def __init__(self) -> None:
        self.cells: dict[CoverageCell, CellResult] = {}
        self.fired: Counter[str] = Counter()

    def register(self, key: StateKey, snapshot: SurfaceSnapshot, role: Role) -> None:
        for element in snapshot.elements:
            cell = CoverageCell(element_template(element), key, role)
            if cell not in self.cells:
                hidden = element.hidden or element.disabled
                self.cells[cell] = CellResult(CellStatus.HIDDEN if hidden else CellStatus.UNTESTED)

    def mark(self, cell: CoverageCell, status: CellStatus, request_ids: tuple[RequestId, ...] = ()) -> None:
        self.cells[cell] = CellResult(status, request_ids)
        if status is not CellStatus.FAILED:
            self.fired[cell.element_template] += 1
        if self.fired[cell.element_template] >= TEMPLATE_SAMPLES:
            for other, result in self.cells.items():
                if other.element_template == cell.element_template and result.status is CellStatus.UNTESTED:
                    self.cells[other] = CellResult(CellStatus.COVERED_BY_TEMPLATE)

    def untested(self) -> list[CoverageCell]:
        return [cell for cell, result in self.cells.items() if result.status is CellStatus.UNTESTED]

    def summary(self) -> dict[str, int]:
        counts = Counter(result.status.value for result in self.cells.values())
        return {status.value: counts.get(status.value, 0) for status in CellStatus}


class Explorer:
    def __init__(
        self,
        adapter: ExplorerAdapter,
        *,
        book: CanaryBook | None = None,
        budget: Budget | None = None,
        planner: Planner | None = None,
        on_step: Callable[[Explorer], None] | None = None,
    ) -> None:
        self.adapter, self.role = adapter, adapter.role
        self.on_step = on_step
        self.book = book or CanaryBook()
        self.budget = budget or Budget()
        self.planner = planner
        self.states: dict[StateKey, SurfaceSnapshot] = {}
        self.depth: dict[StateKey, int] = {}
        self.checkpoints: dict[StateKey, Checkpoint] = {}
        self.edges: list[Edge] = []
        self.ledger = Ledger()
        self.endpoints: dict[tuple[str, str, str], Endpoint] = {}
        self.flows: list[CanaryFlow] = []
        self.held: list[tuple[RequestId, RequestClass, Disposition]] = []
        self.actions = 0
        self._quiet = 0
        self._priority: list[CoverageCell] = []
        self._filled: set[str] = set()

    async def run(self) -> Report:
        current, _ = await self._enter(await self.adapter.observe_surface(), 0)
        try:
            stop = await self._explore(current)
        except RuntimeError as exc:
            stop = f"error: {exc}"
        return self.report(stop)

    async def _explore(self, current: StateKey) -> str:
        dry_rounds = 0
        stop = "budget"
        deadline = time.monotonic() + self.budget.seconds if self.budget.seconds else None
        while self.actions < self.budget.actions:
            if deadline and time.monotonic() > deadline:
                stop = "time"
                break
            if self._quiet >= self.budget.plateau or not self.ledger.untested():
                if not self.planner or dry_rounds >= self.budget.plateau_rounds:
                    stop = "plateau" if self.ledger.untested() else "frontier"
                    break
                before = len(self.states) + len(self.endpoints)
                self._priority = [c for c in await self.planner(self) if c in self.ledger.cells]
                self._quiet = 0
                if not self._priority and not self.ledger.untested():
                    stop = "frontier"
                    break
                dry_rounds = dry_rounds + 1 if len(self.states) + len(self.endpoints) == before else 0
            pick = self._next()
            if pick is None:
                stop = "frontier"
                break
            cell, element = pick
            if cell.state != current:
                snapshot = await self.adapter.restore(self.checkpoints[cell.state])
                restored = state_key(snapshot, self.role)
                self._filled.clear()
                if restored in self.states:
                    self.states[restored] = snapshot
                self._note_canaries(snapshot, restored)
                fresh = self._element(cell) if restored == cell.state else None
                if fresh is None:
                    self.ledger.mark(cell, CellStatus.FAILED)
                    current = restored
                    continue
                current, element = cell.state, fresh
            current = await self._fire(current, cell, element)
            if self.on_step:
                self.on_step(self)
        return stop

    def report(self, stop: str) -> Report:
        return Report(
            stop=stop,
            actions=self.actions,
            states=len(self.states),
            edges=list(self.edges),
            coverage=self.ledger.summary(),
            untested=self.ledger.untested(),
            endpoints=list(self.endpoints.values()),
            flows=list(self.flows),
            held=list(self.held),
        )

    async def _enter(self, snapshot: SurfaceSnapshot, depth: int) -> tuple[StateKey, bool]:
        key = state_key(snapshot, self.role)
        if key in self.states:
            self.states[key] = snapshot
            return key, False
        self.states[key], self.depth[key] = snapshot, depth
        self.checkpoints[key] = await self.adapter.checkpoint()
        self.ledger.register(key, snapshot, self.role)
        return key, True

    def _note_canaries(self, snapshot: SurfaceSnapshot, key: StateKey) -> None:
        for handle in snapshot.canaries_seen:
            source = self.book.sources.get(handle)
            if source and source.state != key:
                flow = CanaryFlow(handle, source, snapshot.url_template, self.role)
                if flow not in self.flows:
                    self.flows.append(flow)

    def _element(self, cell: CoverageCell) -> Element | None:
        for element in self.states[cell.state].elements:
            if element_template(element) == cell.element_template:
                return element
        return None

    def _score(self, cell: CoverageCell, element: Element) -> float:
        score = 3.0 if not self.ledger.fired[cell.element_template] else 0.5
        if WEIGHTY.search(element.name_template):
            score += 2.0
        if element.role in FILLABLE:
            score += 5.0
        if element.listeners:
            score += 0.5
        return score - 0.2 * self.depth[cell.state]

    def _next(self) -> tuple[CoverageCell, Element] | None:
        while self._priority:
            cell = self._priority.pop(0)
            element = self._element(cell)
            if element and self.ledger.cells[cell].status is CellStatus.UNTESTED:
                return cell, element
        best: tuple[float, int, str, CoverageCell, Element] | None = None
        for cell in self.ledger.untested():
            element = self._element(cell)
            if element is None:
                continue
            rank = (self._score(cell, element), -self.depth[cell.state], cell.element_template, cell, element)
            if best is None or rank[:3] > best[:3]:
                best = rank
        return (best[3], best[4]) if best else None

    async def _fill_rest(self, current: StateKey) -> None:
        """Before a button press, fill every field on this page not yet filled during this visit."""
        for other in self.states[current].elements:
            template = element_template(other)
            if other.role not in FILLABLE or other.hidden or other.disabled or template in self._filled:
                continue
            target = CoverageCell(template, current, self.role)
            await self.adapter.perform(Fill(other.ref, self.book.mint(target)))
            self.actions += 1
            self._filled.add(template)
            if target in self.ledger.cells and self.ledger.cells[target].status is CellStatus.UNTESTED:
                self.ledger.mark(target, CellStatus.FIRED)

    async def _fire(self, current: StateKey, cell: CoverageCell, element: Element) -> StateKey:
        if element.role in PRESSABLE:
            await self._fill_rest(current)
        action: ExplorerAction = (
            Fill(element.ref, self.book.mint(cell)) if element.role in FILLABLE else Click(element.ref)
        )
        outcome = await self.adapter.perform(action)
        self.actions += 1
        if isinstance(action, Fill):
            self._filled.add(cell.element_template)
        novel = False
        for request in outcome.requests:
            key = (request.method, request.origin, request.url_template)
            known = self.endpoints.get(key)
            if known is None:
                known = self.endpoints[key] = Endpoint(request.method, request.origin, request.url_template)
                novel = True
            if not set(request.param_names) <= known.param_names or not set(request.body_keys) <= known.body_keys:
                novel = True
            known.param_names.update(request.param_names)
            known.body_keys.update(request.body_keys)
            known.roles.add(self.role)
            known.triggers.add(cell.element_template)
        status = CellStatus.FIRED if outcome.ok else CellStatus.FAILED
        for held in await self.adapter.pending_requests():
            proposed = classify(held, element.name_template)
            result = await self.adapter.resolve_request(held.id, PROPOSAL[proposed], proposed_class=proposed)
            self.held.append((held.id, proposed, result.applied))
            key = (held.method, held.origin, held.url_template)
            if key not in self.endpoints:
                novel = True
                self.endpoints[key] = Endpoint(held.method, held.origin, held.url_template, executed=False)
            entry = self.endpoints[key]
            entry.body_keys.update(held.body_keys)
            entry.roles.add(self.role)
            entry.triggers.add(cell.element_template)
            entry.executed = entry.executed or result.applied is Disposition.ALLOW
            if result.applied is Disposition.DENY:
                status = CellStatus.BLOCKED_DESTRUCTIVE
            elif result.applied is Disposition.HUMAN_REVIEW and status is not CellStatus.BLOCKED_DESTRUCTIVE:
                status = CellStatus.HELD
        after = await self.adapter.observe_surface()
        key, new_state = await self._enter(after, self.depth[current] + 1)
        if key != current:
            self._filled.clear()
        writes = any(r.method not in ("GET", "HEAD", "OPTIONS") for r in outcome.requests)
        self.edges.append(Edge(current, action, key, tuple(r.id for r in outcome.requests), writes))
        self._note_canaries(after, key)
        self.ledger.mark(cell, status, tuple(r.id for r in outcome.requests))
        self._quiet = 0 if novel or new_state else self._quiet + 1
        return key
