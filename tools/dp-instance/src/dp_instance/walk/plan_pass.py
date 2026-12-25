"""The plan pass: every step of the platform's graph planned, six processes at a time.

Every plan reads the Component Outputs as the pass found them; a plan publishes nothing, so no
plan changes what another reads. Steps start in the platform's order, each only once every step
it depends on has ended. What those steps say for their dependents settles whether it starts
(`_Pass.unplanned`): behind a step with changes it is deferred, left for its turn; behind a
blocking check that didn't pass it is blocked; behind a step in error it is held. None of those
three is started, but a destroy's check deferred behind a step with changes: it is planned for its
items, what has to be removed outside the platform, and stays deferred, so a destroy's first plan
names all that work. What it reads is published by steps destroyed after it, so its items are
those of its turn. A step in error doesn't end the pass; a refusal does. Each step is shown in
the platform's order once it and every step before it has ended.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import cast

from .. import clock, components, declaration
from ..components import Call
from ..outcome import CHANGE, CHANGES, CHECK, DEFERRED, ERROR, NO_CHANGES, Left, SignIn, Stop
from ..processes import STEPS_AT_ONCE
from ..record import now
from ..sequence import Node
from .graph import Graph

# How a check ends, besides a step's own endings, and how each of its items ends: `waived` for a
# placeholder, which nothing checks yet, or, with what was found, for a fault it only flags.
PASSED = "passed"
NOT_PASSED = "not-passed"
WAIVED = "waived"
# A step held back behind a blocking check that didn't pass, or behind a step so held: it is
# never planned.
BLOCKED = "blocked"
# A step held back behind a step in error, or behind a step so held: it is never planned.
HELD = "held"
# Every ending of a step's plan this dp-instance reads.
ENDINGS = (NO_CHANGES, CHANGES, DEFERRED, ERROR, PASSED, NOT_PASSED, BLOCKED)
# How a plan's summary counts a step the configuration switches off, however it ended.
NOT_USED = "not-used"
# How the screen says a check didn't pass, wherever it shows it: whether it blocks.
NOT_PASSED_BLOCKING = "not passed, blocking"
NOT_PASSED_NON_BLOCKING = "not passed, non-blocking"
# How the screen says a check passed that flags a fault, which holds nothing back, and one with an
# item nothing checks.
FLAGGED = "flagged"
NOT_CHECKED = "not checked"
# What a step's ending means for the steps that depend on it: they go on, are deferred behind
# it, or are held back.
GO = "go"
DEFER = "defer"
HOLD = "hold"
DEPENDENTS = (GO, DEFER, HOLD)
# The stop reason that ends the pass whichever step raised it: the run lock was lost.
LOCK_LOST = "lock-lost"
# A decision's key, by which the walk tells whether a plan made again is the one it showed;
# it is never shown.
DIGEST = "digest"
# Endings with nothing to report: such a step is counted, not shown.
QUIET = (NO_CHANGES, PASSED)
# The reason the pass gives when it defers a deploy step's plan behind another step.
BEHIND = "it goes after {on}, which isn't done yet."


def step_name(place: int, entry: str) -> str:
    """The step `repository/component/step` as the screen names it, its place in the run's walk
    first: `[45] datahub/client-package`. Component keys are unique across the platform."""
    name = entry.split("/", 1)[-1]
    return f"[{place}] {name}" if place else name


def named(node: Node) -> str:
    """A step of the run's walk as the screen names it (`step_name`)."""
    return step_name(node.place, node.id)


def flags(item: dict) -> bool:
    """Whether a check's item is a fault it flags without holding anything back: waived, with what
    was found. A waived one that says nothing is one nothing checks."""
    return item.get("result") == WAIVED and bool(item.get("found"))


def unchecked(item: dict) -> bool:
    """Whether a check's item is work nothing checks, so nobody knows here whether it is done."""
    return item.get("result") == WAIVED and not item.get("found")


@dataclass
class Planned:
    """How one step's plan ended, from which its screen lines, its event and `plan.json` are
    written."""

    node: Node
    # One of `ENDINGS`, and one of `DEPENDENTS`.
    status: str
    dependents: str
    # Whether a process was started for its plan, and whether a step it depends on held it
    # back.
    started: bool = True
    held: bool = False
    summary: str | None = None
    # Each decision its changes need, publishing or withdrawing outputs included.
    decisions: tuple[dict, ...] = ()
    stale_outputs: tuple[str, ...] = ()
    # What it is deferred behind, `{"on", "message"}`.
    deferred: dict | None = None
    # What it failed with.
    message: str | None = None
    # A check's items, each `{"what", "responsibility", "result", "found", "needs"}`.
    items: tuple[dict, ...] = ()
    # What a blocked or held step is behind, `{"on"}`.
    blocked: dict | None = None
    plan_file: Path | None = None
    seconds: float = 0.0
    # When its plan started and ended, and how long it waited, ready, for one of the
    # `STEPS_AT_ONCE` slots; a step not started has no times.
    started_at: str | None = None
    ended_at: str | None = None
    slot_wait: float | None = None
    # Whether the configuration uses the step; its finished event says so when it doesn't.
    enabled: bool = True
    # A refusal, like those `steps --json` gives, which ends the pass; and the sign-in to renew
    # it ended on.
    refusal: Stop | None = field(default=None, repr=False)
    sign_in: SignIn | None = None

    @property
    def id(self) -> str:
        return self.node.id

    @property
    def counted(self) -> str:
        """How a plan's summary counts it: a step the configuration switches off, with nothing
        to change, as not used, a check that didn't pass or flags a fault as it is shown, and one
        that passed with an item nothing checks as not checked."""
        if not self.enabled and self.status in QUIET:
            return NOT_USED
        return self.shown or (NOT_CHECKED if self.unchecked else self.status)

    @property
    def shown(self) -> str | None:
        """The words a check that didn't pass is shown in, which say whether it blocks, or one
        that passed and flags a fault; None for any other ending."""
        if not self.node.step.check:
            return None
        if self.status == PASSED and any(map(flags, self.items)):
            return FLAGGED
        if self.status != NOT_PASSED:
            return None
        return NOT_PASSED_BLOCKING if self.node.blocks else NOT_PASSED_NON_BLOCKING

    @property
    def blocks(self) -> bool:
        """Whether it is a check that blocks and didn't pass."""
        return self.node.blocks and self.status == NOT_PASSED

    @property
    def found(self) -> tuple[str, ...]:
        """What a check found of each item that didn't pass, a line each."""
        return tuple(
            str(item.get("found") or item.get("what"))
            for item in self.items
            if item.get("result") == NOT_PASSED
        )

    @property
    def unchecked(self) -> bool:
        """Whether it is a check that passed with an item nothing checks."""
        return self.status == PASSED and any(map(unchecked, self.items))

    @property
    def waits(self) -> str:
        """What a deferred step waits for: the step it goes after, as its `deferred` says."""
        return str((self.deferred or {}).get("message") or "")

    def left(self) -> Left | None:
        """What it leaves outstanding, if anything: a change, a deferral, a step blocked, or a
        check that blocks and didn't pass."""
        if self.status == CHANGES:
            return Left(self.id, CHANGE, self.summary or "has changes")
        if self.status == DEFERRED:
            return Left(self.id, DEFERRED, self.waits)
        if self.status in (BLOCKED, HELD):
            return Left(self.id, DEFERRED, f"{self.status} behind {(self.blocked or {}).get('on')}")
        if self.blocks:
            return Left(self.id, CHECK, "; ".join(self.found) or "didn't pass")
        return None

    def describe(self) -> dict:
        return {
            "entry": self.id,
            "repository": self.node.repository,
            "component": self.node.component,
            "step": self.node.step.name,
            "type": self.node.step.type,
            "status": self.status,
            "started": self.started,
            "summary": self.summary,
            "decisions": [shown(item) for item in self.decisions],
            "stale_outputs": list(self.stale_outputs),
            "deferred": self.deferred,
            "message": self.message,
            "items": list(self.items),
            "blocked": self.blocked,
            "plan_file": str(self.plan_file) if self.plan_file else None,
            "seconds": round(self.seconds, 1),
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "slot_wait": None if self.slot_wait is None else round(self.slot_wait, 1),
        }


# A decision that publishes or withdraws Component Outputs, rather than planning a root.
OUTPUTS = "outputs"
# A Terraform plan's counts as a step's plan reads them, in the order Terraform lists them.
COUNTED = (
    ("import", "to import"),
    ("create", "to add"),
    ("update", "to change"),
    ("replace", "to replace"),
    ("destroy", "to destroy"),
    ("forget", "to forget"),
    ("move", "to move"),
)


def _counted(counts: Iterable[dict], published: int = 0) -> str:
    """Terraform plans' counts added up, without the zeros, with ``published`` Component Outputs
    counted as outputs too."""
    found = list(counts)
    total = {key: sum(int(item.get(key) or 0) for item in found) for key, _ in COUNTED}
    said = [f"{total[key]} {words}" for key, words in COUNTED if total[key]]
    outputs = sum(int(item.get("output") or 0) for item in found) + published
    if outputs:
        said.append(f"{outputs} output{'s' if outputs != 1 else ''} to change")
    return ", ".join(said)


def published(decisions: Iterable[dict]) -> int:
    """How many Component Outputs a step's decisions publish or withdraw: each such decision's
    summary lists them after its colon, as in `withdraws its outputs: storage_network`."""
    return sum(
        len(
            [
                name
                for name in str(item.get("summary") or "").partition(":")[2].split(",")
                if name.strip()
            ]
        )
        or 1
        for item in decisions
        if item.get("kind") == OUTPUTS
    )


def step_plan(decisions: Iterable[dict], summary: str | None) -> str | None:
    """What a step's plan changes, in Terraform's words: its plans' counts and the Component
    Outputs it publishes or withdraws, without the zeros, or a native step's own summary."""
    found = list(decisions)
    counted = [item["counts"] for item in found if isinstance(item.get("counts"), dict)]
    outputs = published(found)
    if not counted and not outputs:
        return summary
    return _counted(counted, outputs) or summary


# How a step's summary says it publishes or withdraws Component Outputs, which its counts show.
OUTPUT_PARTS = ("publishes its outputs:", "withdraws its outputs:")


def applied_said(planned: str | None, applied: str | None, shown: str | None) -> str | None:
    """What a step's apply says it did that neither its plan's summary nor its line, ``shown``,
    says already: each part of its summary, between semicolons, past the outputs it publishes
    or withdraws, or None."""
    known = {*_parts(planned), *_parts(shown)}
    told = [
        part for part in _parts(applied) if part not in known and not part.startswith(OUTPUT_PARTS)
    ]
    return "; ".join(told) or None


def _parts(summary: str | None) -> list[str]:
    return [part.strip() for part in (summary or "").split(";") if part.strip()]


def shown(decision: dict) -> dict:
    """A decision as a plan shows it, without its `digest`, which only the walk reads."""
    return {key: value for key, value in decision.items() if key != DIGEST}


def ending(node: Node, call: Call, plan_file: Path | None = None) -> Planned:
    """How a step's `plan --step` ended, from its finished event.

    A command that ended before its step finished, as for a sign-in to renew or a refusal, is the
    step's error, in the command's own words; a refusal also keeps its stop, which ends the pass.
    A plan with changes but no decision is an error, as is an ending this dp-instance doesn't
    read.
    """
    events = call.finished(node.step.name)
    written = plan_file if plan_file is not None and plan_file.is_file() else None
    if not events:
        refused = declaration.refusal(call.result or {}, node.command)
        said = refused.message if refused is not None else call.message
        if refused is None and call.status != ERROR:
            said = f"its plan ended without saying how the step ended: {said}"
        return Planned(
            node,
            ERROR,
            HOLD,
            message=said,
            seconds=call.seconds,
            refusal=refused,
            sign_in=call.sign_in,
        )
    event = events[-1]
    status, dependents = event.get("status"), event.get("dependents")
    if status not in ENDINGS:
        said = f"its plan ended {status!r}, which this dp-instance doesn't read"
        return Planned(node, ERROR, HOLD, message=said, seconds=call.seconds)
    if dependents not in DEPENDENTS:
        said = f"its plan's `dependents` is {dependents!r}, which this dp-instance doesn't read"
        return Planned(node, ERROR, HOLD, message=said, seconds=call.seconds)
    if status == CHANGES and not event.get("decisions"):
        # Every change carries a decision, so nothing is applied without approval.
        said = (
            "its plan has changes with no decision to approve, which this dp-instance doesn't apply"
        )
        return Planned(node, ERROR, HOLD, message=said, seconds=call.seconds)
    if status == CHANGES and written is None and plan_file is not None:
        written = outputs_plan(plan_file, node, event)
    return planned(node, event, written, call.seconds)


def outputs_plan(plan_file: Path, node: Node, event: dict) -> Path | None:
    """Write the plan of a step whose changes are its published Component Outputs alone, which
    no component writes a file for, so every step with changes has one; None for another step."""
    decisions = event.get("decisions") or []
    if not decisions or any(item.get("kind") != OUTPUTS for item in decisions):
        return None
    said = [str(item.get("summary") or "") for item in decisions]
    lines = [
        f"# {node.step.name}: {step_plan(decisions, None)}",
        "",
        *(line[:1].upper() + line[1:] for line in said),
    ]
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return plan_file


def planned(
    node: Node, event: dict, plan_file: Path | None = None, seconds: float = 0.0
) -> Planned:
    """How a step ended, as its finished event says."""
    # A finished event carries its status.
    status = cast(str, event.get("status"))
    return Planned(
        node,
        status,
        event["dependents"],
        summary=event.get("summary"),
        decisions=tuple(event.get("decisions") or ()),
        stale_outputs=tuple(event.get("stale_outputs") or ()),
        deferred=event.get("deferred"),
        message=event.get("message") if status == ERROR else None,
        items=tuple(event.get("items") or ()),
        blocked=event.get("blocked"),
        plan_file=plan_file,
        seconds=seconds,
        enabled=event.get("enabled") is not False,
    )


def held_back(graph: Graph, node: Node, ended: dict[str, Planned]) -> tuple[str | None, str | None]:
    """The first step the node is held back behind, and the first it is deferred behind.

    Every step it depends on must have ended. One holds it back by saying `HOLD` or by being held
    back itself, and defers it by saying `DEFER`.
    """
    blocks = behind = None
    for needed in graph.depends_on(node.id):
        found = ended[needed]
        if found.held or found.dependents == HOLD:
            blocks = blocks or needed
        elif found.dependents == DEFER:
            behind = behind or needed
    return blocks, behind


def not_started(node: Node, behind: Planned) -> Planned:
    """A step no process is started for, behind a step that holds it back: blocked behind a
    blocking check that didn't pass, or behind a step so blocked, which names that check;
    otherwise held behind the step in error, or the step held itself, which names that step."""
    if behind.blocks or behind.status == BLOCKED:
        on = behind.id if behind.blocks else (behind.blocked or {}).get("on", behind.id)
        return Planned(node, BLOCKED, HOLD, started=False, held=True, blocked={"on": on})
    on = behind.id if behind.status == ERROR else (behind.blocked or {}).get("on", behind.id)
    return Planned(node, HELD, HOLD, started=False, held=True, blocked={"on": on})


def deferred_behind(node: Node, on: str) -> Planned:
    """A step left for its turn behind a step with changes: it isn't planned now, and the steps
    that depend on it are deferred too."""
    deferred = {"on": on, "message": BEHIND.format(on=on)}
    return Planned(node, DEFERRED, DEFER, started=False, deferred=deferred)


def planned_ahead(node: Node, without: Planned | None) -> bool:
    """Whether a step left for its turn is a destroy's check of work done outside, planned for
    its items all the same."""
    return (
        without is not None
        and without.status == DEFERRED
        and node.destroy
        and node.step.destroy == declaration.ITEMS
    )


def _ahead(start: Callable[[Node], Planned], deferred: Planned) -> Planned:
    """A destroy's check ``deferred`` behind a step with changes, with the items its plan finds,
    or, when that plan found none, why: its error, or what the component deferred it behind. A
    refusal still ends the pass."""
    found = start(deferred.node)
    if found.status in (PASSED, NOT_PASSED):
        why = None
    elif found.status == DEFERRED:
        why = f"its component deferred it: {found.waits or 'it said nothing'}"
    else:
        why = found.message or f"its plan ended {found.status}"
    return replace(
        deferred,
        started=True,
        items=found.items if why is None else (),
        message=why,
        seconds=found.seconds,
        refusal=found.refusal,
    )


def timed(work: Callable[[], Planned], waited: float) -> Planned:
    """A step's plan with when it started and ended, and ``waited``, its wait for a slot."""
    started = now()
    found = work()
    return replace(found, started_at=started, ended_at=now(), slot_wait=waited)


def _ended(node: Node, work: Callable[[], Planned]) -> Planned:
    """How a step's plan ended: a plan that stops ends the step in error, timed like any other,
    and a lost run lock ends the pass too."""
    try:
        return work()
    except Stop as stop:
        lost = stop.detail.get("reason") == LOCK_LOST
        return Planned(node, ERROR, HOLD, message=stop.message, refusal=stop if lost else None)


@dataclass
class _Pass:
    """One plan pass over a graph: the steps not started yet, those being planned, and how each
    has ended."""

    graph: Graph
    start: Callable[[Node], Planned]
    show: Callable[[Planned], None]
    # Steps that have ended already, which the pass takes as they are and doesn't show again.
    known: dict[str, Planned] = field(default_factory=dict)
    ended: dict[str, Planned] = field(init=False, default_factory=dict)
    # The steps not started yet, in the platform's order.
    waiting: list[Node] = field(init=False)
    running: dict[Future[Planned], Node] = field(init=False, default_factory=dict)
    # When each step ready to start found every slot taken, by its id.
    ready: dict[str, float] = field(init=False, default_factory=dict)
    # How many steps are shown, and the stop that ends the pass.
    shown: int = field(init=False, default=0)
    stopped: Stop | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.ended = dict(self.known)
        self.waiting = [node for node in self.graph.nodes if node.id not in self.known]

    def settled(self, node: Node) -> bool:
        """Whether every step the node depends on has ended."""
        return all(needed in self.ended for needed in self.graph.depends_on(node.id))

    def unplanned(self, node: Node) -> Planned | None:
        """How a settled step ends without being started: behind a step that holds it back, or
        deferred behind a step with changes; None when it is planned."""
        blocks, after = held_back(self.graph, node, self.ended)
        if blocks is not None:
            return not_started(node, self.ended[blocks])
        if after is not None:
            return deferred_behind(node, after)
        return None

    def _launch(self, pool: ThreadPoolExecutor) -> None:
        """End or start each settled step, in the platform's order, starting as many as
        `STEPS_AT_ONCE` allows."""
        # Read once, so a step that never waited records no wait.
        at = clock.monotonic()
        # A step depends only on earlier steps, so one ended here settles those after it.
        for node in list(self.waiting):
            if not self.settled(node):
                continue
            without = self.unplanned(node)
            if without is not None and not planned_ahead(node, without):
                self.waiting.remove(node)
                self.ended[node.id] = without
            elif len(self.running) < STEPS_AT_ONCE:
                self.waiting.remove(node)
                work = (
                    partial(self.start, node)
                    if without is None
                    else partial(_ahead, self.start, without)
                )
                waited = at - self.ready.pop(node.id, at)
                self.running[pool.submit(timed, partial(_ended, node, work), waited)] = node
            else:
                self.ready.setdefault(node.id, at)

    def _show_ready(self) -> None:
        """Show each step, in the platform's order, once it and every step before it has ended."""
        order = self.graph.nodes
        while self.shown < len(order) and order[self.shown].id in self.ended:
            if order[self.shown].id not in self.known:
                self.show(self.ended[order[self.shown].id])
            self.shown += 1

    def _collect(self) -> None:
        """Take the ending of each step whose plan has ended, waiting a moment for one."""
        # Wait in short turns: on Windows a wait with no timeout can't be interrupted.
        done, _ = wait(self.running, timeout=components.WAKE_SECONDS, return_when=FIRST_COMPLETED)
        for future in done:
            node = self.running.pop(future)
            found = future.result()
            self.stopped = self.stopped or found.refusal
            self.ended[node.id] = found

    def run(self) -> list[Planned]:
        """Plan every step and return each step's ending in the platform's order."""
        total = len(self.graph.nodes)
        with ThreadPoolExecutor(max_workers=STEPS_AT_ONCE) as pool:
            while self.running or (self.stopped is None and len(self.ended) < total):
                if self.stopped is None:
                    self._launch(pool)
                self._show_ready()
                if self.running:
                    self._collect()
            if self.stopped is not None:
                raise self.stopped
            self._show_ready()
        return [self.ended[node.id] for node in self.graph.nodes]


def plan_pass(
    graph: Graph,
    start: Callable[[Node], Planned],
    show: Callable[[Planned], None],
    known: dict[str, Planned] | None = None,
) -> list[Planned]:
    """Plan every step of ``graph``, `STEPS_AT_ONCE` at a time; each step's ending, in order.

    ``start`` runs on a worker thread, and ``show`` on this thread, in the platform's order. A
    step whose process can't start ends in error, and the pass goes on. A refusal, a lost run lock
    or an engine too old ends the pass: nothing more starts, the steps under way finish, and the
    stop is raised. A step whose engine is too old isn't shown. The steps ``known`` holds have
    ended already: the pass plans every other step, as though they had just ended so.
    """
    return _Pass(graph, start, show, known or {}).run()
