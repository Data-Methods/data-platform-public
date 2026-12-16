"""An apply's question and its walk, after the opening plan has saved each deploy step's plan.

The saved plan is the approval, as a Terraform plan file is: once its decisions are approved, the
step's apply runs with that plan, applies exactly it and asks nothing. At a terminal one question
covers every change: it follows the plan's report, which lists each step whose plan changes
something, and counts them. `--auto-approve`
covers only changes that destroy nothing; each destroy or replacement still asks a person at a
terminal, unless `--approve-destroys` is given too, which covers each one the plan names: those are
shown, and the run's record lists them as each step applies. A destroy that names nothing always
asks. Without a terminal, a change not covered ends the apply before anything applies, exit 2,
naming the command to run next. Ctrl-C at a question stops the apply, exit 2, as a "no" does.

The steps then go in the platform's order, where "depends on" means the graph's edges alone. A
deferred or blocked step, or one that depends on a step whose apply said `defer`, is planned
again in its turn. The opening yes, as `--auto-approve` does, covers a change so planned that
destroys nothing (`settings.ASK_AGAIN_FOR_DEFERRED_STEPS`); one that destroys or replaces is
asked about again. A step that says `hold`, or is still deferred in its turn, holds back the
steps that depend on it while everything else applies, and the apply ends exit 2; at a terminal,
without `--auto-approve`, a check that blocks and didn't pass shows its count of items and its
file and offers `r` to run it again once that work is done. One that is its component's last step
holds no step back, so the walk goes past it, offers `r` once everything else has had its turn,
and ends exit 2 naming it while it doesn't pass. A check that doesn't block holds
nothing back and is listed at the end. A step in error, or whose saved plan is stale, ends the
apply, exit 1, with nothing after it applied; one that waits on running work ends it, exit 2.
Once a component's last step is done, its applied commit is recorded (`outputs mark-applied`).
An apply that finishes runs what its command finishes with (`finish`); one that ends otherwise
leaves the next apply nothing but the platform as it is.

Each step the walk runs is shown once, at how it ends: its line, its plan's counts, and why when
it didn't pass, is held back or waits. A step in error says only `error`; its ending says why.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from rich.text import Text

from .. import adoption, components, handoffs
from ..components import Call
from ..outcome import (
    CHANGE,
    CHANGES,
    CHECK,
    DEFERRED,
    ERROR,
    NO_CHANGES,
    Left,
    Stop,
    naming,
)
from ..screen import WAITING_ON, Block, grouped
from ..sequence import Node
from .graph import Graph
from .plan_pass import (
    BLOCKED,
    DEFER,
    DEPENDENTS,
    HOLD,
    PASSED,
    Planned,
    applied_said,
    ending,
    named,
    step_plan,
)
from .planning import (
    BLOCKING_NOT_PASSED,
    DESTROYS,
    READERS,
    REMAINING,
    STOPPED_AT,
    Ending,
    Planning,
    asked,
    blocking,
    check_rows,
    destroyed,
    destroys,
    failures,
    in_log,
    opening_question,
    planned_changes,
    remaining,
    said_outcome,
)
from .settings import (
    APPLY_WITH_BLOCKED_STEPS,
    ASK_AGAIN_FOR_DEFERRED_STEPS,
    NOTHING,
    ONLY_IF_DESTROYING,
)

PART = "Apply"
APPLIED = "applied"
# How a step's apply ends before the step finishes: a decision nobody approved, or running work.
DECIDING = "deciding"
WAITING = "waiting"
# The reason an apply a person interrupted stopped, as its record keeps it.
INTERRUPTED = "interrupted"
# Words in a component's apply error meaning its saved plan is stale: a native step's plan
# changed, a Terraform step's inputs or sources changed, or Terraform found the state moved. The
# engine gives no reason code for it, so the message is matched.
STALE = (
    "its plan isn't the one saved",
    "aren't the ones its saved plan was made from",
    "Saved plan is stale",
)
# The commands an ending that leaves something names to continue.
# The answers before anything applies, and in a step's turn, after the steps before it applied.
BEFORE = [("y", "apply"), ("n", "apply nothing")]
DESTROY = [("y", "destroy"), ("n", "destroy nothing")]
IN_TURN = [("y", "apply"), ("n", "stop here")]
# The answers at a check that blocks and didn't pass, at a terminal.
RETRY = [("r", "retry"), ("q", "stop")]
# What replaces those answers once `r` is pressed, so the screen reads as what happened.
RETRYING = "retrying..."
# Below the opening plan's destroys that `--approve-destroys` lets through.
APPROVED_BY_FLAG = "Approved by --approve-destroys."
# The run record's list of the destroys `--approve-destroys` let through, a step each.
APPROVED_DESTROYS = "approved_destroys"


def stale(message: str | None) -> bool:
    """Whether a step's error says its saved plan is no longer its plan."""
    return any(said in (message or "") for said in STALE)


def covered(decision: dict) -> bool:
    """Whether `--auto-approve` covers a decision: it destroys nothing."""
    return not destroys(decision)


def named_destroys(decision: dict) -> bool:
    """Whether `--approve-destroys` covers a decision: it destroys and names what it destroys.

    One that names nothing is left to a person, since the run's record couldn't list it.
    """
    return destroys(decision) and bool(decision.get("destroyed"))


def counts(
    block: Block, decisions: Sequence[dict], summary: str | None, told: str | None = None
) -> None:
    """Show what a step's plan changes below its line, in one line: its counts, or its summary,
    then what its apply ``told`` beside them."""
    said = "; ".join(part for part in (step_plan(decisions, summary), told) if part)
    if said:
        block.say(Text(said))


def why(block: Block, *lines: str, style: str = "orange1") -> None:
    """Show why a step ended as it did below its line, a row each."""
    block.say(*(Text(line, style=style) for line in lines))


@dataclass
class Applied:
    """How a deploy step's apply ended, and what that means for the steps that depend on it.

    Before the step finishes it can end `deciding`, on a decision nobody approved, or `waiting`,
    on running work.
    """

    status: str
    dependents: str | None = None
    summary: str | None = None
    message: str | None = None
    decision: dict | None = None
    waiting: dict = field(default_factory=dict)
    sign_in: str | None = None
    seconds: float = 0.0
    # Each pull request's URL its apply reported, and the last state reported.
    pull_requests: dict[str, str | None] = field(default_factory=dict)


def reported(call: Call) -> dict[str, str | None]:
    """Each pull request a call reported, in the last state it reported it in."""
    found: dict[str, str | None] = {}
    for event in call.events:
        if event.get("event") == "pull_request" and event.get("url"):
            found[str(event["url"])] = event.get("state")
    return found


def applied(node: Node, call: Call) -> Applied:
    """How a step's `apply --step` ended.

    A sign-in to renew is an error naming its command, as is a status this dp-instance doesn't
    read, `deferred` among them: each step is planned again in its turn, so its apply waits on
    nothing.
    """
    ended = _applied(node, call)
    ended.pull_requests = reported(call)
    return ended


def moved(call: Call) -> bool | None:
    """Whether a call said, as it started, that its component's Terraform state is in its
    account; None when it said nothing of it, as a component without an initial deployment."""
    said = [event.get("moved") for event in call.events if event.get("event") == "state"]
    return bool(said[-1]) if said else None


def _applied(node: Node, call: Call) -> Applied:
    events = call.finished(node.step.name)
    if events:
        event = events[-1]
        status, dependents = event.get("status"), event.get("dependents")
        if status not in (APPLIED, NO_CHANGES, ERROR):
            said = f"its apply ended {status!r}, which this dp-instance doesn't read"
            return Applied(ERROR, message=said, seconds=call.seconds)
        if dependents not in DEPENDENTS:
            said = (
                f"its apply's `dependents` is {dependents!r}, which this dp-instance doesn't read"
            )
            return Applied(ERROR, message=said, seconds=call.seconds)
        message = event.get("message") if status == ERROR else None
        return Applied(status, dependents, event.get("summary"), message, seconds=call.seconds)
    result = call.result or {}
    if call.waiting.get("command"):
        return Applied(
            ERROR, message=call.message, sign_in=call.waiting["command"], seconds=call.seconds
        )
    if call.status == CHANGES and isinstance(result.get("decision"), dict):
        # The component's message says how to approve in its own terms; dp-instance asks its way.
        decision = result["decision"]
        said = str(decision.get("summary") or "it named no summary")
        return Applied(DECIDING, message=said, decision=decision, seconds=call.seconds)
    if call.status == CHANGES and call.waiting:
        return Applied(WAITING, message=call.message, waiting=call.waiting, seconds=call.seconds)
    said = (
        call.message
        if call.status == ERROR
        else f"its apply ended without saying how: {call.message}"
    )
    return Applied(ERROR, message=said, seconds=call.seconds)


class Applying:
    def __init__(
        self,
        planning: Planning,
        graph: Graph,
        opening: Sequence[Planned],
        *,
        command: str,
        auto_approve: bool,
        approve_destroys: bool = False,
        finish: Callable[[], None] | None = None,
        marking: bool = True,
        on_applied: Callable[[Node, Applied], None] | None = None,
        before_applying: Callable[[], None] | None = None,
        deregistering: Collection[str] | None = None,
        destroying: bool = False,
    ):
        self.planning = planning
        self.session = planning.session
        self.screen = planning.screen
        self.record = planning.record
        # The run's log, as an ending that names it says it.
        self.log = planning.relative(planning.record.log_path)
        self.graph = graph
        self.opening = {item.id: item for item in opening}
        # Each step's latest ending: its opening plan's, until it plans or runs again.
        self.latest = dict(self.opening)
        # The command a stop names to run next.
        self.command = command
        self.auto = auto_approve
        # `--approve-destroys` counts only with `--auto-approve`, as the command line requires.
        self.destroys_approved = auto_approve and approve_destroys
        # The digests of the approved decisions, those of them that destroy and that the flag
        # approved, which the run's record lists, and whether a person answered yes to the
        # opening question, which covers a later change that destroys nothing.
        self.approved: set[str] = set()
        self.by_flag: set[str] = set()
        self.said_yes = False
        # Whether a person interrupted a question, which stops the apply as a "no" does.
        self.interrupted = False
        # The steps that applied, and those whose apply said `defer`: what a deferring step
        # applied changes what its dependents' opening plans read, so they are planned again.
        self.applied: set[str] = set()
        self.deferring: set[str] = set()
        # The steps that hold back what depends on them, and each step held back, by what.
        self.blocking: set[str] = set()
        self.held: dict[str, str] = {}
        self.finish = finish
        # Whether each component's applied commit is recorded once its last step is done, and
        # what runs after a step's apply that the walk goes on from.
        self.marking = marking
        self.on_applied = on_applied
        # What runs once, before the first step's apply starts; a stop there applies nothing.
        self.before_applying = before_applying
        # The components whose record the walk deletes once their last destroy is done: by
        # default, those listed `enabled: false`.
        self.deregistering = frozenset(planning.off if deregistering is None else deregistering)
        # Whether the run is `destroy`, whose one question asks to destroy what it lists.
        self.destroying = destroying
        # The steps held back behind a blocking check that didn't pass, which are counted, not
        # shown.
        self.blocked: set[str] = set()
        # Each component's last step, by its repository and key.
        self.last = {(node.repository, node.component): node.id for node in graph.nodes}
        # Each check's block as it was last shown, and the last step shown.
        self._checks: dict[str, Block] = {}
        self._shown: str | None = None
        # Each pull request an adoption step's apply reported: the component whose step reported
        # it, and the last state reported.
        self.adoptions: dict[str, tuple[str, str | None]] = {}
        self._index = 0
        # Whether the walk shows its part: an apply whose plan found nothing ends after the plan.
        self._walked = False
        # Whether the plan's report was shown.
        self.reported = False

    # The question -----------------------------------------------------------------------

    def by_flag_covers(self, decision: dict) -> bool:
        """Whether `--approve-destroys` lets a destroy through: given with `--auto-approve`, and
        the decision names what it destroys."""
        return self.destroys_approved and named_destroys(decision)

    def covers(self, decision: dict) -> bool:
        """Whether a decision is approved without a question: it destroys nothing, and
        `--auto-approve` or the opening yes covers it, or `--approve-destroys` covers it."""
        return ((self.auto or self.said_yes) and covered(decision)) or self.by_flag_covers(decision)

    def covers_in_turn(self, decision: dict) -> bool:
        """Whether a decision of a plan made in its turn is approved without a question: it
        destroys nothing, and `--auto-approve` covers it, or the opening yes as
        `settings.ASK_AGAIN_FOR_DEFERRED_STEPS` says; or `--approve-destroys` covers it."""
        opening = self.said_yes and ASK_AGAIN_FOR_DEFERRED_STEPS == ONLY_IF_DESTROYING
        return ((self.auto or opening) and covered(decision)) or self.by_flag_covers(decision)

    def shown(self) -> list[Planned]:
        """What the question shows: each step with changes, those that destroy first, then each
        deferred step."""
        changed = [item for item in self.opening.values() if item.status == CHANGES]
        first = [item for item in changed if any(destroys(decision) for decision in item.decisions)]
        rest = [item for item in changed if item not in first]
        deferred = [item for item in self.opening.values() if item.status == DEFERRED]
        return [*first, *rest, *deferred]

    def ask(
        self,
        steps: Sequence[Planned],
        choices: list[tuple[str, str]],
        *,
        opening: bool = False,
        show: bool = False,
    ) -> bool:
        """Ask whether to apply the steps' changes, listing what they destroy, replace or revoke;
        whether the answer is yes.

        The opening question counts the steps the plan's report lists above it; any other is
        about one step, which it shows first when ``show``, as the report didn't. Ctrl-C at the
        question is a "no" that marks the apply interrupted.
        """
        if opening and self.destroying:
            said = "Destroy all of these?"
        elif opening:
            # It counts what the report lists above it, each step once, so the two tie out.
            said = opening_question(steps)
        else:
            (planned,) = steps
            if show:
                self.show_change(planned)
            said = f"Apply {named(planned.node)}'s change?"
        self.show_destroys(steps)
        if opening and self.destroying:
            self.screen.section(READERS, self.reader_lines())
        try:
            return self.screen.choose(choices, said) == "y"
        except KeyboardInterrupt:
            self.interrupted = True
            return False

    def show_change(self, planned: Planned) -> None:
        """Show one step's change, as the plan's report shows each."""
        self.screen.lines([Text(), *self.planning.change_lines(planned)])

    def show_destroys(self, steps: Sequence[Planned]) -> None:
        """List what the steps destroy, replace or revoke, by step."""
        self.screen.section(DESTROYS, grouped(destroyed(steps)), "bold yellow")

    def reader_lines(self) -> list[Text]:
        """Each step left standing that reads what the destroy removes, with the outputs it reads."""
        return [
            Text(f"- {reader}: {', '.join(outputs)}")
            for reader, outputs in self.planning.readers.items()
        ]

    def left_of(self, planned: Planned) -> Left:
        """A change or a deferred step left unapproved."""
        if planned.status == DEFERRED:
            summary = planned.waits + (f"; its plan: {planned.summary}" if planned.summary else "")
            return Left(planned.id, DEFERRED, summary)
        return Left(planned.id, CHANGE, planned.summary or "has changes")

    def run_next(self) -> str:
        """The sentence naming the command to run next at a stop that needs a person."""
        if self.auto:
            return f"Run `{self.command}` at a terminal."
        return f"Run `{self.command}` at a terminal, or `{self.command} --auto-approve`."

    def unattended(self) -> str:
        """Why a change shown stops an apply without a terminal."""
        if not self.auto:
            return "the changes shown need approval"
        if self.destroys_approved:
            return "a change shown destroys something it doesn't name"
        return "a change shown destroys or replaces"

    def question(self) -> Ending | None:
        """Ask once whether to apply the changes, listing each destroy or replacement; None once
        everything shown is approved, else how the apply ends, applying nothing.

        With `--auto-approve`, each step with a change it doesn't cover is asked about alone.
        """
        shown = self.shown()
        if not shown:
            return None
        decisions = [
            decision for planned in planned_changes(shown) for decision in planned.decisions
        ]
        uncovered = [decision for decision in decisions if not self.covers(decision)]
        # A deferred step's plan is made in its turn, which only a yes or `--auto-approve` covers.
        waiting = not self.auto and any(item.status == DEFERRED for item in shown)
        if (uncovered or waiting) and self.screen.interactive:
            if self.auto:
                for planned in planned_changes(shown):
                    if all(self.covers(decision) for decision in planned.decisions):
                        continue
                    if not self.ask([planned], BEFORE):
                        return self.declined(shown)
            elif self.ask(
                asked(self.opening.values()),
                DESTROY if self.destroying else BEFORE,
                opening=True,
            ):
                self.said_yes = True
            else:
                return self.declined(shown)
        elif uncovered or waiting:
            left = [self.left_of(item) for item in shown]
            said = f"Nothing was applied: {self.unattended()}. {self.run_next()}"
            return Ending(CHANGES, said, tuple(left))
        self.approved |= {str(decision.get("digest")) for decision in decisions}
        self.approve_by_flag(
            [
                planned
                for planned in planned_changes(shown)
                if all(self.covers(decision) for decision in planned.decisions)
            ]
        )
        return None

    def approve_by_flag(self, steps: Sequence[Planned]) -> None:
        """Show what `--approve-destroys` lets through of the steps' destroys, none of which a
        person was asked about, and keep them for the run's record."""
        flagged = [
            planned
            for planned in steps
            if any(self.by_flag_covers(decision) for decision in planned.decisions)
        ]
        if not flagged:
            return
        self.by_flag |= {
            str(decision.get("digest"))
            for planned in flagged
            for decision in planned.decisions
            if self.by_flag_covers(decision)
        }
        self.show_destroys(flagged)
        self.screen.blank()
        self.screen.note(APPROVED_BY_FLAG, "bold yellow")

    def opening_error(self) -> Ending | None:
        """How the apply ends when the opening plan has errors, naming the first."""
        errors = [item for item in self.opening.values() if item.status == ERROR]
        if not errors:
            return None
        command = next((item.sign_in for item in errors if item.sign_in), None)
        return Ending(
            ERROR,
            naming(f"{failures(errors)} Nothing was applied. {in_log(self.log)}", command),
            (),
            {"errors": [{"entry": item.id, "message": item.message} for item in errors]},
        )

    def refuse_blocked(self) -> Ending | None:
        """Under `settings.APPLY_WITH_BLOCKED_STEPS` `nothing`, how an apply ends whose opening
        plan has a blocked step: it applies nothing, naming the check the first is behind; None
        otherwise."""
        blocked = [item for item in self.opening.values() if item.status == BLOCKED]
        if APPLY_WITH_BLOCKED_STEPS != NOTHING or not blocked:
            return None
        steps = "1 step is" if len(blocked) == 1 else f"{len(blocked)} steps are"
        left = tuple(found for item in self.opening.values() if (found := item.left()) is not None)
        return Ending(
            CHANGES,
            f"Nothing was applied: {steps} blocked behind blocking checks that didn't pass.",
            left,
            {"stopped_at": (blocked[0].blocked or {}).get("on")},
        )

    def declined(self, shown: list[Planned]) -> Ending:
        left = tuple(self.left_of(item) for item in shown)
        if self.interrupted:
            said = f"Nothing was applied: interrupted at the question. {self.asked_again()}"
            return Ending(CHANGES, said, left, {"reason": INTERRUPTED})
        return Ending(CHANGES, "Nothing was applied: the changes weren't approved.", left)

    def asked_again(self) -> str:
        """The sentence naming the command to run next after an interrupted question."""
        return f"Run `{self.command}` to be asked again."

    # The walk ---------------------------------------------------------------------------

    def walk(self) -> Ending:
        """Show the opening plan's report, as `plan` shows it, and ask, then apply each step in
        its turn; how the apply ends. An error in the opening plan applies nothing."""
        stopped = self.opening_error()
        if stopped is None:
            self.planning.report(list(self.opening.values()))
            self.reported = True
            stopped = self.refuse_blocked() or self.question()
        if stopped is not None:
            return self.ended(stopped)
        quiet = (NO_CHANGES, PASSED)
        self._walked = any(item.status not in quiet for item in self.opening.values())
        if self._walked:
            self.screen.stage(PART)
            self.screen.begin(PART)
        try:
            stopped = self.turns()
        except Stop as stop:
            reason = {"reason": stop.detail["reason"]} if stop.detail.get("reason") else {}
            stopped = Ending(ERROR, stop.message, detail=reason)
        except KeyboardInterrupt:
            stopped = Ending(ERROR, "Interrupted.", detail={"reason": INTERRUPTED})
        ending = self.completed() if stopped is None else stopped
        if self.interrupted:
            # Whatever the question it interrupted, the run's record says why it stopped, and
            # nothing more is started.
            ending.detail["reason"] = INTERRUPTED
        return self.ended(ending)

    def turns(self) -> Ending | None:
        """Each step's turn; how the apply ends when one of them ends it."""
        for node in self.graph.nodes:
            self._index += 1
            self.planning.at(node)
            stopped = self.turn(node)
            if stopped is None and self.ends_component(node):
                stopped = self.mark(node)
            if stopped is not None:
                return stopped
        return self.offer_again()

    def ends_component(self, node: Node) -> bool:
        """Whether a step is its component's last, so that, when it is a check, no step waits on
        it: a check publishes nothing another component reads."""
        return self.last[(node.repository, node.component)] == node.id

    def depends_applied(self, node: Node) -> bool:
        """Whether a step it depends on said `defer` when it applied in this run."""
        return any(needed in self.deferring for needed in self.graph.depends_on(node.id))

    def name(self, step: str) -> str:
        """A step of the walk by its `repository/component/step`, as the screen names it."""
        return named(self.latest[step].node)

    def behind(self, node: Node) -> str | None:
        """The step holding a step back: one it depends on that holds back its dependents or was
        held back itself."""
        return next(
            (
                needed
                for needed in self.graph.depends_on(node.id)
                if needed in self.blocking or needed in self.held
            ),
            None,
        )

    def turn(self, node: Node) -> Ending | None:
        blocked = self.behind(node)
        if blocked is not None:
            self.held[node.id] = blocked
            block = self.block(node)
            if blocked in self.blocked or self.latest[blocked].blocks:
                # Behind a blocking check that didn't pass it is counted, never shown.
                self.blocked.add(node.id)
                block.finish(BLOCKED)
                block.detail = {"blocked": {"on": blocked}}
                self.emit(node, block)
                return None
            block.finish(DEFERRED)
            block.add("Deferred:", f"held back behind {blocked}, which isn't done")
            held = f"held back behind {self.name(blocked)}, which isn't done"
            why(block, held, style="yellow")
            self.show(node, block)
            return None
        if not node.deploys:
            return self.check(node)
        return self.deploy(node)

    def check(self, node: Node) -> Ending | None:
        """Run a check in its turn; at a terminal, one that blocks and didn't pass can be run
        again, alone, once the work it waits on is done. The walk goes past one that is its
        component's last step, which `offer_again` asks about."""
        opening = self.opening[node.id]
        if opening.status == PASSED and not self.depends_applied(node):
            return None
        found = self.run_check(node)
        while found.blocks and not self.ends_component(node):
            answer = self.retry()
            if answer == "q":
                said = f"Stopped at {named(node)}, which didn't pass"
                return Ending(
                    CHANGES,
                    f"{said}; nothing after it was applied.",
                    (Left(node.id, CHECK, "; ".join(found.found) or "didn't pass"),),
                    {"stopped_at": node.id},
                )
            if answer != "r":
                if APPLY_WITH_BLOCKED_STEPS == NOTHING:
                    said = f"Stopped at {named(node)}, which didn't pass"
                    return Ending(
                        CHANGES,
                        f"{said}; nothing after it was applied.",
                        (Left(node.id, CHECK, "; ".join(found.found) or "didn't pass"),),
                        {"stopped_at": node.id},
                    )
                break
            found = self.run_check(node, again=True)
        if found.status == ERROR:
            return self.error(node, found.message, found.sign_in)
        if found.dependents == HOLD:
            self.blocking.add(node.id)
        return None

    def offer_again(self) -> Ending | None:
        """Once every step has had its turn, offer at a terminal to run again each blocking check
        the walk went past; one that passes has its component's applied commit recorded. None
        unless one ends in error."""
        for node in self.graph.nodes:
            if not self.not_passed(node.id) or not self.ends_component(node):
                continue
            while (found := self.latest[node.id]).blocks:
                if self.screen.interactive and not self.auto and self._shown != node.id:
                    # Other steps were shown after it, so the question shows it again.
                    self.screen.show(self._checks[node.id])
                    self._shown = node.id
                if self.retry() != "r":
                    return None
                self.planning.at(node)
                self.run_check(node, again=True)
            if found.status == ERROR:
                return self.error(node, found.message, found.sign_in, after=False)
            if found.dependents != HOLD:
                self.blocking.discard(node.id)
                stopped = self.mark(node)
                if stopped is not None:
                    return stopped
        return None

    def run_check(self, node: Node, *, again: bool = False) -> Planned:
        """Run a check, the live line saying so, then show it as it ended, with its count of
        items and its file; how it ended."""
        live = Block("", self.planning.footer)
        live.message = f"{'Retrying' if again else 'Checking'} {named(node)}"
        call = self.run_live(live, node, "apply", *self.step_arguments(node))
        found = ending(node, call)
        self.latest[node.id] = found
        file = self.planning.write_file(found)
        block = self.block(node)
        block.finish(said_outcome(found), found.shown)
        block.seconds = live.elapsed()
        check_rows(block, found, file, self.planning.in_run)
        block.detail = {"items": list(found.items)}
        if found.status == DEFERRED:
            block.add("Deferred:", found.waits)
            why(block, found.waits, style="yellow")
        if found.status == ERROR:
            block.add("Failure:", found.message or "it ended in error without saying why")
        self._checks[node.id] = block
        self.show(node, block)
        return found

    def retry(self) -> str | None:
        """At a terminal without `--auto-approve`, ask whether to run the check just shown again,
        once its work is done, or stop the apply: `r` or `q`; None without a person to ask.
        Ctrl-C at the question is a `q` that marks the apply interrupted."""
        if not self.screen.interactive or self.auto:
            return None
        try:
            return self.screen.choose(RETRY, becomes={"r": RETRYING})
        except KeyboardInterrupt:
            self.interrupted = True
            return "q"

    def deploy(self, node: Node) -> Ending | None:
        """Plan the step again when its turn needs it, ask when its change isn't approved, then
        apply it; the step's block is shown once, at how it ends, after any question."""
        opening = self.opening[node.id]
        again = opening.status in (DEFERRED, BLOCKED) or self.depends_applied(node)
        if not again and opening.status != CHANGES:
            return None
        block = self.block(node)
        planned = opening
        if again:
            planned = self.plan_again(node, block)
            if planned.status == ERROR:
                return self.error(node, planned.message, planned.sign_in)
            if planned.status == DEFERRED:
                self.blocking.add(node.id)
                return None
            if planned.status != CHANGES:
                return None
        waited = self.screen.waited
        stopped = self.approve(node, planned, planned.decisions, again=again)
        block.waited += self.screen.waited - waited
        if stopped is not None:
            self.show_planned(node, block, planned)
            return stopped
        self.record_by_flag(node, planned)
        return self.apply(node, block, planned)

    def plan_again(self, node: Node, block: Block) -> Planned:
        """Plan a step in its turn, showing it only when it ends there, in error or deferred."""
        block.outcome = "planning"
        planned = self.interruptible(block, lambda: self.planning.start(node, again=True))
        self.latest[node.id] = planned
        if planned.status not in (NO_CHANGES, CHANGES):
            self.show_planned(node, block, planned)
        return planned

    def show_planned(self, node: Node, block: Block, planned: Planned) -> None:
        """Show a step that ends at its plan: in error, deferred, or with a change not applied."""
        block.finish(planned.status)
        if planned.status == ERROR:
            block.add("Failure:", planned.message or "its plan ended in error without saying why")
        if planned.status == DEFERRED:
            block.add("Deferred:", planned.waits)
        said = step_plan(planned.decisions, planned.summary)
        if planned.status in (CHANGES, DEFERRED) and said:
            block.add("Step Plan:", said)
            counts(block, planned.decisions, planned.summary)
        if planned.status == DEFERRED:
            why(block, planned.waits, style="yellow")
        if planned.plan_file is not None and planned.decisions:
            block.add("Plan File:", self.planning.relative(planned.plan_file))
        self.show(node, block)

    def approve(
        self, node: Node, planned: Planned, decisions: Sequence[dict], *, again: bool
    ) -> Ending | None:
        """Make sure what the step is about to apply is approved, asking when it isn't; None
        once it is, else how the apply ends. ``again`` means it was planned in its turn.
        """
        unapproved = [item for item in decisions if str(item.get("digest")) not in self.approved]
        if not unapproved:
            return None
        covers = self.covers_in_turn if again else self.covers
        if all(covers(item) for item in unapproved):
            flagged = [item for item in unapproved if self.by_flag_covers(item)]
            if flagged:
                self.screen.blank()
                self.screen.note(
                    f"{named(node)} destroys or revokes something, which --approve-destroys "
                    "approves.",
                    "bold yellow",
                )
                self.show_change(planned)
                self.show_destroys([planned])
                self.by_flag |= {str(item.get("digest")) for item in flagged}
            self.allow(decisions)
            return None
        # Under the default settings, only a destroy planned in a step's turn asks again.
        destroying = again and any(destroys(item) for item in unapproved)
        if destroying:
            said = f"{named(node)} destroys or revokes something"
        elif again:
            said = f"{named(node)} has a change first planned in its turn"
        else:
            said = f"{named(node)}'s change isn't approved"
        self.screen.blank()
        then = "so it asks again" if self.screen.interactive else "so the apply stops here"
        self.screen.note(f"{said}, {then}." if destroying else f"{said}.", "bold yellow")
        if self.screen.interactive:
            if self.ask([planned], IN_TURN, show=True):
                self.allow(decisions)
                return None
            if self.interrupted:
                return Ending(
                    CHANGES,
                    f"{said}, and its question was interrupted; the steps before it were "
                    f"applied. {self.asked_again()}",
                    (Left(node.id, CHANGE, "its question was interrupted"),),
                    {"reason": INTERRUPTED},
                )
            summary = "it wasn't approved"
            return Ending(
                CHANGES,
                f"{said}, and it wasn't approved.",
                (Left(node.id, CHANGE, summary),),
            )
        left = (Left(node.id, CHANGE, planned.summary or "has changes"),)
        if destroying and self.destroys_approved:
            said = f"{named(node)} destroys something it doesn't name"
        return Ending(CHANGES, f"{said}; the steps before it were applied. {self.run_next()}", left)

    def record_by_flag(self, node: Node, planned: Planned) -> None:
        """Add the destroys `--approve-destroys` let through of a step to the run's record,
        saved before the step applies, so a run cut off while it applies still names them."""
        flagged = [item for item in planned.decisions if str(item.get("digest")) in self.by_flag]
        if not flagged:
            return

        def added(kind: str) -> int:
            return sum(int((item.get("counts") or {}).get(kind) or 0) for item in flagged)

        self.record.data.setdefault(APPROVED_DESTROYS, []).append(
            {
                "step": node.id,
                "destroyed": sorted(str(name) for item in flagged for name in item["destroyed"]),
                "replace": added("replace"),
                "destroy": added("destroy"),
            }
        )
        self.record.save()

    def allow(self, decisions: Sequence[dict]) -> None:
        self.approved |= {str(item.get("digest")) for item in decisions}

    def apply(self, node: Node, block: Block, planned: Planned) -> Ending | None:
        """Apply the step's saved plan, which its component takes as approved.

        A component that still stops at a decision ends the apply in error.
        """
        if self.before_applying is not None:
            self.before_applying()
            self.before_applying = None
        block.outcome = "applying"
        ended = self.run_saved(block, node)
        if ended.status == DECIDING:
            ended = Applied(
                ERROR,
                message=f"its apply asked for a decision its saved plan doesn't hold: {ended.message}",
            )
        stopped = self.applied_ending(node, block, ended, planned)
        if stopped is None and self.on_applied is not None:
            self.on_applied(node, ended)
        if stopped is None and ended.status == APPLIED:
            self.applied.add(node.id)
        if stopped is None and ended.dependents == DEFER:
            self.deferring.add(node.id)
        if stopped is None and ended.dependents == HOLD:
            self.blocking.add(node.id)
        return stopped

    def run_saved(self, block: Block, node: Node) -> Applied:
        """Run a deploy step's apply with its saved plan, its block live; how it ended.

        A missing saved plan is an error, and nothing runs.
        """
        saved = self.planning.saved_plan(node)
        record = saved.with_name(f"{saved.name}.json") if saved is not None else None
        if record is None or not record.is_file():
            missing = self.planning.relative(saved) if saved is not None else "none"
            return Applied(ERROR, message=f"its saved plan, {missing}, isn't there")
        call = self.run_live(
            block, node, "apply", *self.step_arguments(node), "--saved-plan", str(saved)
        )
        ended = applied(node, call)
        if node.adoption:
            self.adoptions.update(
                (url, (node.component, state)) for url, state in ended.pull_requests.items()
            )
        return ended

    def applied_ending(
        self, node: Node, block: Block, ended: Applied, planned: Planned
    ) -> Ending | None:
        """Show how a step's apply of ``planned`` ended; None when the walk goes on."""
        block.finish({DECIDING: CHANGES}.get(ended.status, ended.status))
        said = step_plan(planned.decisions, ended.summary)
        told = applied_said(planned.summary, ended.summary, said)
        if said:
            block.add("Step Plan:", said)
        if told:
            block.add("Applied:", told)
        if (said or told) and ended.status != ERROR:
            counts(block, planned.decisions, ended.summary, told)
        if ended.status == ERROR:
            block.add("Failure:", ended.message or "it ended in error without saying why")
        if ended.status == WAITING:
            block.add("Waiting:", ended.message or "it waits on running work")
            running = [str(item) for item in ended.waiting.get("running") or []]
            for item in running:
                block.add("Still Running:", item)
            why(block, *running)
        self.show(node, block)
        if ended.status == ERROR:
            return self.error(node, ended.message, ended.sign_in)
        if ended.status == WAITING:
            return Ending(
                CHANGES,
                f"{named(node)} waits on running work: {ended.message}",
                (Left(node.id, CHECK, ended.message or "it waits on running work"),),
            )
        return None

    def error(
        self, node: Node, message: str | None, sign_in: str | None = None, *, after: bool = True
    ) -> Ending:
        """How the apply ends in error at the step, naming the sign-in to renew, if any;
        ``after`` says that the error left the steps after it unapplied."""
        said = (message or "it said nothing").rstrip(".")
        left = " Nothing after it was applied." if after else ""
        said = naming(f"{named(node)} failed: {said}.{left} {in_log(self.log)}", sign_in)
        return Ending(ERROR, said, (), {"errors": [{"entry": node.id, "message": message}]})

    def mark(self, node: Node) -> Ending | None:
        """Record the component's applied commit, or delete its record after its destroy, unless
        one of its steps is held back or holds others back, or this walk records neither."""
        if node.destroy and node.component not in self.deregistering:
            return None
        if not node.destroy and not self.marking:
            return None
        steps = [
            item.id
            for item in self.graph.nodes
            if (item.repository, item.component) == (node.repository, node.component)
        ]
        if any(step in self.held or step in self.blocking for step in steps):
            return None
        return self.deregister(node) if node.destroy else self.mark_component(node)

    def mark_component(self, node: Node) -> Ending | None:
        """Record the component's applied commit, which the run record keeps; it is bookkeeping,
        so nothing is shown."""
        cli = self.planning.cli(node.repository, node.command)
        call = cli.run("outputs", "mark-applied", "--json")
        events = call.finished("mark-applied")
        if call.status == ERROR or not events:
            said = f"{node.component}'s applied commit wasn't recorded: {call.message}"
            return Ending(ERROR, naming(said, call.waiting.get("command")))
        commit = str(events[-1].get("commit") or "")
        self.record.data.setdefault("applied_commits", {})[node.component] = commit
        self.record.save()
        return None

    def deregister(self, node: Node) -> Ending | None:
        """Delete the component's record from the Component Outputs, so the instance holds none of
        it; the run record keeps that it did."""
        call = self.planning.cli(node.repository, node.command).run(
            "outputs", "deregister", "--json"
        )
        if call.status == ERROR:
            said = f"{node.component}'s record wasn't deleted: {call.message}"
            return Ending(ERROR, naming(said, call.waiting.get("command")))
        self.record.data.setdefault("deregistered", []).append(node.component)
        self.record.save()
        return None

    # Endings ----------------------------------------------------------------------------

    def completed(self) -> Ending:
        """How the apply ends after every step's turn: finished, or exit 2 for steps held back."""
        stopping = [node.id for node in self.graph.nodes if self.not_passed(node.id)]
        deferred = [step for step in self.blocking if step not in stopping]
        # The checks that hold no step back, which nothing else names.
        past = [step for step in stopping if not self.graph.dependents(step)]
        if not stopping and not deferred and not self.held:
            if self.finish is not None:
                self.finish()
            return Ending(NO_CHANGES, "Applied." if self.applied else "No changes.")
        left = [
            Left(step, CHECK, "; ".join(self.latest[step].found) or "didn't pass")
            for step in stopping
        ]
        left += [Left(step, DEFERRED, self.latest[step].waits) for step in deferred]
        left += [
            Left(step, DEFERRED, f"held back behind {behind}") for step, behind in self.held.items()
        ]
        count = len(deferred) + len(self.held) - len(self.blocked)
        message = "Everything else was applied."
        if self.blocked:
            steps = "1 step" if len(self.blocked) == 1 else f"{len(self.blocked)} steps"
            message = f"{steps} blocked; everything else was applied."
        if count:
            behind = ", ".join(
                named(node)
                for node in self.graph.nodes
                if node.id in self.blocking and node.id not in past
            )
            steps = "1 step wasn't" if count == 1 else f"{count} steps weren't"
            message = f"Held back behind {behind}: {steps} done, and everything else was applied."
        if past:
            checks = ", ".join(self.name(step) for step in past)
            message = f"{checks} didn't pass; {message[:1].lower()}{message[1:]}"
        return Ending(CHANGES, message, tuple(left))

    def not_passed(self, step: str) -> bool:
        """Whether a step is a blocking check that didn't pass and that the walk went past."""
        return step in self.blocking and self.latest[step].blocks

    def adoption_prs(self, ending: Ending, checks: Sequence[Planned]) -> list[str]:
        """What is left of each Managed Repository's Adoption PR the apply's steps reported that
        is still outstanding, a line each, unless a check that didn't pass, among ``checks``,
        names it. None is listed when they can't be read, which the ending says and which never
        changes how the apply ended."""
        found: list[dict] = []
        try:
            found = self.still_outstanding(interrupted=ending.detail.get("reason") == INTERRUPTED)
        except Stop as stop:
            ending.detail["adoption_unread"] = stop.message
        except KeyboardInterrupt:
            ending.detail["adoption_unread"] = "interrupted"
        ending.detail["adoption_prs"] = found
        return [
            f"{adoption.left(item).capitalize()} the Adoption PR {item['url']}"
            for item in found
            if not handoffs.names(checks, item["url"])
        ]

    def still_outstanding(self, *, interrupted: bool) -> list[dict]:
        """The Adoption PRs still outstanding of the components that maintain those the apply's
        steps reported, read now, since one can be released while the apply runs. An apply that
        was ``interrupted`` starts no process to read them."""
        reported = adoption.reported(self.adoptions)
        if not reported:
            return []
        if interrupted:
            raise KeyboardInterrupt
        with self.screen.busy("Reading the Adoption PRs"):
            return adoption.outstanding(
                adoption.read(
                    self.session.instance,
                    self.planning.copies,
                    {item["managed_by"] for item in reported},
                )
            )

    def ended(self, ending: Ending) -> Ending:
        """The ending: the blocking checks that didn't pass, then those that don't block, each
        with its count of items and its file, then the Adoption PRs still outstanding. Before the walk,
        the plan's report just shown lists the checks."""
        latest = [self.latest[node.id] for node in self.graph.nodes]
        ending.detail["handoffs"] = self.planning.files(latest)
        self.screen.end(steps=self._index)
        past = [item for item in latest if self.not_passed(item.id)]
        if past:
            ending.detail["went_past"] = [item.id for item in past]
        if ending.status == CHANGES:
            said = {item.entry for item in ending.left}
            ending.left += tuple(
                found for item in past if item.id not in said and (found := item.left()) is not None
            )
        stopped, left = blocking(latest), remaining(latest)
        adoptions = (
            self.adoption_prs(ending, [*stopped, *left])
            if ending.status != ERROR or self.applied
            else []
        )
        # "Stopped at" heads the list only when the walk stopped at one of them.
        heading = STOPPED_AT if ending.detail.get("stopped_at") else BLOCKING_NOT_PASSED
        if self._index or not self.reported:
            self.screen.lines(self.planning.check_lines(heading, stopped))
            self.screen.lines(self.planning.check_lines(REMAINING, left))
        if left:
            ending.detail["not_passed"] = [item.id for item in left]
        if self.blocked:
            ending.detail["blocked"] = sorted(self.blocked)
        self.screen.section(WAITING_ON, [Text(f"- {line}") for line in adoptions])
        if ending.detail.get("adoption_unread"):
            self.screen.blank()
            self.screen.labelled(
                "Adoption PR:", f"not read now: {ending.detail['adoption_unread']}"
            )
        ending.detail["applied"] = sorted(self.applied)
        return ending

    # Running a step ---------------------------------------------------------------------

    def step_arguments(self, node: Node) -> list[str]:
        return [
            "--step",
            node.step.name,
            *(["--destroy"] if node.destroy else []),
            *(["--foundation"] if node.foundation else []),
            "--platform-version",
            self.planning.manifest.platform_version,
            "--json",
        ]

    def run_live(self, block: Block, node: Node, *arguments: str) -> Call:
        """One command of a step's component, its block live meanwhile."""
        cli = self.planning.cli(node.repository, node.command)
        return self.interruptible(block, lambda: cli.run(*arguments))

    def interruptible[T](self, block: Block, work: Callable[[], T]) -> T:
        """Run ``work``, which starts a step's process, on its own thread, its block live.

        It waits in short turns so an interrupt is taken at once; on Windows a wait with no
        timeout can't be interrupted.
        """

        def waited(future: Future[T]) -> T:
            while not wait([future], timeout=components.WAKE_SECONDS).done:
                pass
            return future.result()

        with ThreadPoolExecutor(max_workers=1) as pool:
            return self.screen.run_live(block, waited, pool.submit(work))

    def block(self, node: Node) -> Block:
        return Block(
            named(node),
            self.planning.footer,
            run=self.record.id,
            entry=node.id,
            repository=node.repository,
            component=node.component,
            step=node.step.name,
            type=node.step.type,
        )

    def show(self, node: Node, block: Block) -> None:
        self.screen.show(block)
        self._shown = node.id
        self.emit(node, block)

    def emit(self, node: Node, block: Block) -> None:
        """Write a step's event and keep how it ended in the run's record, showing nothing."""
        self.screen.emit(block.event())
        walked = self.record.data.setdefault("walk", {})
        walked[node.id] = {"outcome": block.outcome, "seconds": round(block.elapsed(), 1)}
        self.record.save()
