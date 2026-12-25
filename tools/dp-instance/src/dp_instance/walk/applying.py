"""An apply's question and its walk, after the opening plan has saved each deploy step's plan.

The saved plan is the approval, as a Terraform plan file is: once its decisions are approved, the
step's apply runs with that plan, applies exactly it and asks nothing. At a terminal one question
covers every change: it follows the plan's report, which lists each step whose plan changes
something, and counts them. `--auto-approve`
covers only changes that destroy nothing; each destroy or replacement still asks a person at a
terminal, unless `--approve-destroys` is given too, which covers each one the plan names: those are
shown, and the run's record lists them as each step applies. A destroy that names nothing always
asks, as does a step that only asks a person to confirm something. Without a terminal, a change
not covered ends the apply before anything applies, exit 2, naming the command to run next. Ctrl-C
at a question stops the apply, exit 2, as a "no" does.

The steps then go in the platform's order, where "depends on" means the graph's edges alone. A
deferred or blocked step, or one that depends on a step whose apply said `defer`, is planned
again in its turn. The opening yes, as `--auto-approve` does, covers a change so planned that
destroys nothing; one that destroys, replaces or asks a person to confirm something is asked about
again. A step that says `hold`, or is still deferred in
its turn, holds back the steps that depend on it while everything else applies, and the apply ends
exit 2; at a terminal,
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
from contextlib import suppress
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
    QUESTION,
    Left,
    SignIn,
    Stop,
    ended_by,
    naming,
)
from ..screen import WAITING_ON, Block, grouped
from ..sequence import Node
from . import renewing
from .graph import Graph
from .plan_pass import (
    BLOCKED,
    DEFER,
    DEPENDENTS,
    DIGEST,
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
    CONFIRMS,
    DESTROYS,
    FLAGGED_BY_CHECKS,
    READERS,
    REMAINING,
    STOPPED_AT,
    Ending,
    Planning,
    asked,
    blocking,
    check_rows,
    confirmations,
    confirms,
    destroyed,
    destroys,
    failures,
    flagged,
    in_log,
    opening_question,
    planned_changes,
    remaining,
    said_outcome,
)

PART = "Apply"
APPLIED = "applied"
# What a stop before anything applies says was done.
NOTHING_APPLIED = "Nothing was applied"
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
# The answers at a check that blocks and didn't pass, at a terminal, as at a sign-in to renew.
RETRY = renewing.RETRY
RETRYING = renewing.RETRYING
# Below the opening plan's destroys that `--approve-destroys` lets through.
APPROVED_BY_FLAG = "Approved by --approve-destroys."
# The run record's list of the destroys `--approve-destroys` let through, a step each.
APPROVED_DESTROYS = "approved_destroys"


def stale(message: str | None) -> bool:
    """Whether a step's error says its saved plan is no longer its plan."""
    return any(said in (message or "") for said in STALE)


def covered(decision: dict) -> bool:
    """Whether `--auto-approve` covers a decision: it destroys nothing and asks a person to
    confirm nothing."""
    return not destroys(decision) and not confirms(decision)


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

    Before the step finishes it can end `deciding`, on a decision nobody approved, `waiting`, on
    running work, or `interrupted`, when an interrupt cut it off.
    """

    status: str
    dependents: str | None = None
    summary: str | None = None
    message: str | None = None
    decision: dict | None = None
    waiting: dict = field(default_factory=dict)
    sign_in: SignIn | None = None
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

    A sign-in to renew is an error that keeps the sign-in. So is a status this dp-instance
    doesn't read, `deferred` among them: each step is planned again in its turn, so its apply
    waits on nothing.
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
    if call.sign_in is not None:
        return Applied(ERROR, message=call.message, sign_in=call.sign_in, seconds=call.seconds)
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


def interrupted(stopped: Ending, steps: Sequence[str]) -> Ending:
    """An ending in error at a sign-in to renew whose question was interrupted: it says the same,
    but ends as an interrupted question does, leaving each step's question unanswered."""
    left = tuple(Left(step, QUESTION, "its sign-in wasn't renewed") for step in steps)
    return Ending(CHANGES, stopped.message, left, {**stopped.detail, "reason": INTERRUPTED})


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
        ahead: Sequence[Planned] = (),
        approved: Collection[str] = (),
        by_flag: Collection[str] = (),
        continued: bool = False,
        nothing: str = NOTHING_APPLIED,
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
        # An apply's `--approve-destroys` counts only with `--auto-approve`, as its command line
        # requires; a destroy's says both.
        self.destroys_approved = auto_approve and approve_destroys
        # The digests of the approved decisions, those of them that destroy and that the flag
        # approved, which the run's record lists, and whether a person answered yes to the
        # opening question, which covers a later change that destroys nothing.
        self.approved: set[str] = set(approved)
        self.by_flag: set[str] = set(by_flag)
        self.said_yes = False
        # The steps a later walk destroys, planned now only to be shown and asked about with the
        # rest: a yes approves each decision, which that walk takes only if its own plan matches.
        self.ahead = tuple(ahead)
        # Whether this walk carries on one before it, whose opening question then covered this
        # walk's deferred steps only where their plans match.
        self.continued = continued
        # What a stop before this walk applies anything says was done.
        self.nothing = nothing
        # Whether a person interrupted a question, which stops the apply as a "no" does, the
        # opening plan's question at a sign-in to renew included.
        self.interrupted = planning.interrupted
        # The step whose apply ended last and how, until the walk has taken it as done, so an
        # interrupt meanwhile still says what became of it.
        self.unsettled: tuple[Node, Applied] | None = None
        # The steps that applied, and those whose apply said `defer`: what a deferring step
        # applied changes what its dependents' opening plans read, so they are planned again.
        self.applied: set[str] = set()
        self.deferring: set[str] = set()
        # The steps that hold back what depends on them, and each step held back, by what.
        self.blocking: set[str] = set()
        self.held: dict[str, str] = {}
        # The steps whose turn is over.
        self.turned: set[str] = set()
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
        """Whether `--approve-destroys` lets a destroy through: the decision names what it
        destroys."""
        return self.destroys_approved and named_destroys(decision)

    def covers(self, decision: dict) -> bool:
        """Whether a decision is approved without a question: it is one already approved, or it
        destroys nothing and `--auto-approve` or the opening yes covers it, or
        `--approve-destroys` covers it."""
        return (
            str(decision.get(DIGEST)) in self.approved
            or ((self.auto or self.said_yes) and covered(decision))
            or self.by_flag_covers(decision)
        )

    def shown(self) -> list[Planned]:
        """What the question shows: each step with changes, those that need a person first, then
        each deferred step."""
        found = [*self.opening.values(), *self.ahead]
        changed = [item for item in found if item.status == CHANGES]
        first = [item for item in changed if not all(map(covered, item.decisions))]
        rest = [item for item in changed if item not in first]
        deferred = [item for item in found if item.status == DEFERRED]
        return [*first, *rest, *deferred]

    def ask(
        self,
        steps: Sequence[Planned],
        choices: list[tuple[str, str]],
        *,
        opening: bool = False,
        show: bool = False,
    ) -> bool:
        """Ask whether to apply the steps' changes, listing what they destroy, replace or revoke
        and what they ask a person to confirm; whether the answer is yes.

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
            if any(confirms(decision) for decision in planned.decisions):
                said = f"Confirm {named(planned.node)}?"
                choices = [("y", "confirm"), *choices[1:]]
            else:
                said = f"Apply {named(planned.node)}'s change?"
        self.show_destroys(steps)
        self.screen.section(CONFIRMS, grouped(confirmations(steps)), "bold yellow")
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
        flag = "--approve-destroys" if self.destroying else "--auto-approve"
        return f"Run `{self.command}` at a terminal, or `{self.command} {flag}`."

    def unattended(self, uncovered: Sequence[dict]) -> str:
        """Why a change shown, its decisions ``uncovered``, stops an apply without a terminal."""
        if not self.auto:
            return "the changes shown need approval"
        if not any(map(destroys, uncovered)):
            return "a step shown asks a person to confirm something"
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
        # A deferred step's plan is made in its turn, which only a yes or `--auto-approve` covers;
        # after an earlier walk's yes, only a plan that matches what it approved.
        waiting = (
            not self.auto and not self.continued and any(item.status == DEFERRED for item in shown)
        )
        if (uncovered or waiting) and self.screen.interactive:
            if self.auto:
                for planned in planned_changes(shown):
                    if all(self.covers(decision) for decision in planned.decisions):
                        continue
                    if not self.ask([planned], BEFORE):
                        return self.declined(shown)
            elif self.ask(
                asked([*self.opening.values(), *self.ahead]),
                DESTROY if self.destroying else BEFORE,
                opening=True,
            ):
                self.said_yes = True
            else:
                return self.declined(shown)
        elif uncovered or waiting:
            left = [self.left_of(item) for item in shown]
            said = f"{self.nothing}: {self.unattended(uncovered)}. {self.run_next()}"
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
        """How the apply ends when the opening plan has errors, naming the first, the plans
        shown only for a later walk included, since that walk's question rests on them; at a
        sign-in to renew whose question was interrupted, as `interrupted` says."""
        errors = [item for item in (*self.opening.values(), *self.ahead) if item.status == ERROR]
        if not errors:
            return None
        command = next(
            (item.sign_in.command for item in errors if item.sign_in and item.sign_in.command),
            None,
        )
        stopped = Ending(
            ERROR,
            naming(f"{failures(errors)} {self.nothing}. {in_log(self.log)}", command),
            (),
            {"errors": [{"entry": item.id, "message": item.message} for item in errors]},
        )
        if self.interrupted:
            return interrupted(stopped, [item.id for item in errors])
        return stopped

    def refuse_blocked(self) -> Ending | None:
        """How an apply ends whose opening plan has a blocked step: it applies nothing, naming the
        check the first is behind; None without one."""
        blocked = [item for item in self.opening.values() if item.status == BLOCKED]
        if not blocked:
            return None
        steps = "1 step is" if len(blocked) == 1 else f"{len(blocked)} steps are"
        left = tuple(found for item in self.opening.values() if (found := item.left()) is not None)
        return Ending(
            CHANGES,
            f"{self.nothing}: {steps} blocked behind blocking checks that didn't pass.",
            left,
            {"stopped_at": (blocked[0].blocked or {}).get("on")},
        )

    def declined(self, shown: list[Planned]) -> Ending:
        left = tuple(self.left_of(item) for item in shown)
        if self.interrupted:
            said = f"{self.nothing}: interrupted at the question. {self.asked_again()}"
            return Ending(CHANGES, said, left, {"reason": INTERRUPTED})
        return Ending(CHANGES, f"{self.nothing}: the changes weren't approved.", left)

    def asked_again(self) -> str:
        """The sentence naming the command to run next after an interrupted question."""
        return f"Run `{self.command}` to be asked again."

    # The walk ---------------------------------------------------------------------------

    def walk(self) -> Ending:
        """Show the opening plan's report, as `plan` shows it, and ask, then apply each step in
        its turn; how the apply ends. An error in the opening plan applies nothing."""
        stopped = self.opening_error()
        if stopped is None:
            self.planning.report([*self.opening.values(), *self.ahead], destroying=self.destroying)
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
        except (Stop, OSError) as error:
            stop = ended_by(error)
            reason = {"reason": stop.detail["reason"]} if stop.detail.get("reason") else {}
            stopped = Ending(ERROR, stop.message, detail=reason)
        except KeyboardInterrupt:
            stopped = self.cut_off()
        ending = self.completed() if stopped is None else stopped
        if self.interrupted:
            # Whatever the question it interrupted, the run's record says why it stopped, and
            # nothing more is started.
            ending.detail["reason"] = INTERRUPTED
        return self.ended(ending)

    def cut_off(self) -> Ending:
        """How the apply ends at an interrupt: when it came as a step applied, what became of that
        step, which finishes what it started first."""
        if self.unsettled is None:
            return Ending(ERROR, "Interrupted.", detail={"reason": INTERRUPTED})
        node, ended = self.unsettled
        if ended.status == ERROR:
            stopped = self.error(node, ended.message, ended.sign_in)
            stopped.message = f"Interrupted. {stopped.message}"
            stopped.detail["reason"] = INTERRUPTED
            return stopped
        finished = ended.status in (APPLIED, NO_CHANGES)
        said = f"after {named(node)} applied" if finished else f"while {named(node)} applied"
        return Ending(
            ERROR,
            f"Interrupted {said}. Nothing after it was applied. Run `{self.command}` to go on.",
            detail={"reason": INTERRUPTED},
        )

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
            self.turned.add(node.id)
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
        while True:
            if found.status == ERROR:
                stopped = self.renew(node, found.message, found.sign_in)
                if stopped is not None:
                    return stopped
                found = self.run_check(node, again=True)
                continue
            if not found.blocks or self.ends_component(node):
                break
            if self.retry() != "r":
                return Ending(
                    CHANGES,
                    f"Stopped at {named(node)}, which didn't pass; nothing after it was applied.",
                    (Left(node.id, CHECK, "; ".join(found.found) or "didn't pass"),),
                    {"stopped_at": node.id},
                )
            found = self.run_check(node, again=True)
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
            while (found := self.latest[node.id]).blocks or found.status == ERROR:
                if found.status == ERROR:
                    stopped = self.renew(node, found.message, found.sign_in, after=False)
                    if stopped is not None:
                        return stopped
                else:
                    if self.screen.interactive and not self.auto and self._shown != node.id:
                        # Other steps were shown after it, so the question shows it again.
                        self.screen.show(self._checks[node.id])
                        self._shown = node.id
                    if self.retry() != "r":
                        return None
                self.planning.at(node)
                self.run_check(node, again=True)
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
        self.stop_if_interrupted()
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
            if renewing.asks(self.screen, found.sign_in):
                renewing.say(block, found.message, found.sign_in)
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
        apply it; the step's block is shown once, at how it ends, after any question.

        At a terminal, a plan or apply that ends on a sign-in to renew asks first: `r` plans the
        step again in its turn and applies that plan. A step whose apply ended so, and whose plan
        again has no change, counts as applied.
        """
        opening = self.opening[node.id]
        again = opening.status in (DEFERRED, BLOCKED) or self.depends_applied(node)
        if not again and opening.status != CHANGES:
            return None
        planned = opening
        renewed = False
        while True:
            self.unsettled = None
            block = self.block(node)
            if again:
                planned = self.plan_again(node, block)
                if planned.status == ERROR:
                    stopped = self.renew(node, planned.message, planned.sign_in)
                    if stopped is not None:
                        return stopped
                    continue
                if planned.status == DEFERRED:
                    self.blocking.add(node.id)
                    return None
                if planned.status != CHANGES:
                    if renewed:
                        block.finish(APPLIED)
                        self.show(node, block)
                        self.settle(node, Applied(APPLIED, planned.dependents, planned.summary))
                    return None
            waited = self.screen.waited
            stopped = self.approve(node, planned, planned.decisions, again=again)
            block.waited += self.screen.waited - waited
            if stopped is not None:
                self.show_planned(node, block, planned)
                return stopped
            self.record_by_flag(node, planned)
            ended = self.apply(node, block, planned)
            if ended.status == ERROR:
                stopped = self.renew(node, ended.message, ended.sign_in)
                if stopped is not None:
                    return stopped
                again = renewed = True
                continue
            if ended.status == WAITING:
                return Ending(
                    CHANGES,
                    f"{named(node)} waits on running work: {ended.message}",
                    (Left(node.id, CHECK, ended.message or "it waits on running work"),),
                )
            self.settle(node, ended)
            return None

    def plan_again(self, node: Node, block: Block) -> Planned:
        """Plan a step in its turn, showing it only when it ends there, in error or deferred."""
        block.outcome = "planning"
        planned = self.interruptible(block, lambda: self.planning.start(node, again=True))
        self.stop_if_interrupted()
        self.latest[node.id] = planned
        if planned.status not in (NO_CHANGES, CHANGES):
            self.show_planned(node, block, planned)
        return planned

    def show_planned(self, node: Node, block: Block, planned: Planned) -> None:
        """Show a step that ends at its plan: in error, deferred, or with a change not applied."""
        block.finish(planned.status)
        if planned.status == ERROR:
            block.add("Failure:", planned.message or "its plan ended in error without saying why")
            if renewing.asks(self.screen, planned.sign_in):
                renewing.say(block, planned.message, planned.sign_in)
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
        if all(self.covers(item) for item in unapproved):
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
        # Only a destroy or a confirmation planned in a step's turn asks again.
        destroying = again and any(destroys(item) for item in unapproved)
        confirming = again and any(confirms(item) for item in unapproved)
        if destroying:
            said = f"{named(node)} destroys or revokes something"
        elif confirming:
            said = f"{named(node)} asks a person to confirm something"
        elif again:
            said = f"{named(node)} has a change first planned in its turn"
        else:
            said = f"{named(node)}'s change isn't approved"
        self.screen.blank()
        then = "so it asks again" if self.screen.interactive else "so the apply stops here"
        explained = destroying or (confirming and not self.screen.interactive)
        self.screen.note(f"{said}, {then}." if explained else f"{said}.", "bold yellow")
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

        # A step retried after a sign-in to renew keeps one entry: its last plan's.
        listed = [
            item
            for item in self.record.data.get(APPROVED_DESTROYS, [])
            if item.get("step") != node.id
        ]
        self.record.data[APPROVED_DESTROYS] = listed
        listed.append(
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

    def apply(self, node: Node, block: Block, planned: Planned) -> Applied:
        """Apply the step's saved plan, which its component takes as approved, and show how it
        ended, an interrupted one too, which then ends the walk.

        A component that still stops at a decision ends in error.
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
        self.unsettled = node, ended
        if ended.status == APPLIED:
            # Before anything that can fail or be interrupted, so the ending says it was applied.
            self.applied.add(node.id)
        self.show_applied(node, block, ended, planned)
        self.stop_if_interrupted()
        return ended

    def settle(self, node: Node, ended: Applied) -> None:
        """Take a step's apply as done: run what follows an apply, and keep what it says for the
        steps that depend on it."""
        if self.on_applied is not None:
            self.on_applied(node, ended)
        if ended.status == APPLIED:
            self.applied.add(node.id)
        if ended.dependents == DEFER:
            self.deferring.add(node.id)
        if ended.dependents == HOLD:
            self.blocking.add(node.id)
        self.unsettled = None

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
        if self.interrupted and call.result is None:
            # The interrupt ended the component before it could say how the step ended.
            return Applied(INTERRUPTED)
        ended = applied(node, call)
        if node.adoption:
            self.adoptions.update(
                (url, (node.component, state)) for url, state in ended.pull_requests.items()
            )
        return ended

    def show_applied(self, node: Node, block: Block, ended: Applied, planned: Planned) -> None:
        """Show how a step's apply of ``planned`` ended."""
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
            if renewing.asks(self.screen, ended.sign_in):
                renewing.say(block, ended.message, ended.sign_in)
        if ended.status == WAITING:
            block.add("Waiting:", ended.message or "it waits on running work")
            running = [str(item) for item in ended.waiting.get("running") or []]
            for item in running:
                block.add("Still Running:", item)
            why(block, *running)
        self.show(node, block)

    def renew(
        self, node: Node, message: str | None, sign_in: SignIn | None, *, after: bool = True
    ) -> Ending | None:
        """At a terminal, ask about a step just shown that ended on a sign-in to renew: None to
        run it again; else how the apply ends, as without a terminal, or interrupted. Any other
        error ends the apply."""
        if not renewing.asks(self.screen, sign_in):
            return self.error(node, message, sign_in, after=after)
        answer = renewing.ask(self.screen, self.record, [(node.id, message)])
        if answer == renewing.RETRIED:
            self.planning.at(node)
            return None
        stopped = self.error(node, message, sign_in, after=after)
        if answer == renewing.INTERRUPTED:
            self.interrupted = True
            stopped = interrupted(stopped, (node.id,))
        return stopped

    def error(
        self, node: Node, message: str | None, sign_in: SignIn | None = None, *, after: bool = True
    ) -> Ending:
        """How the apply ends in error at the step, naming the command that renews its sign-in,
        if any; ``after`` says that the error left the steps after it unapplied."""
        said = (message or "it said nothing").rstrip(".")
        left = " Nothing after it was applied." if after else ""
        command = sign_in.command if sign_in is not None else None
        said = naming(f"{named(node)} failed: {said}.{left} {in_log(self.log)}", command)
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
        so nothing is shown unless it ends on a sign-in to renew."""
        cli = self.planning.cli(node.repository, node.command)
        while True:
            call = cli.run("outputs", "mark-applied", "--json")
            events = call.finished("mark-applied")
            if call.status != ERROR and events:
                break
            said = f"{node.component}'s applied commit wasn't recorded: {call.message}"
            stopped = self.renew_outputs(node, "mark-applied", said, call.sign_in)
            if stopped is not None:
                return stopped
        commit = str(events[-1].get("commit") or "")
        self.record.data.setdefault("applied_commits", {})[node.component] = commit
        self.record.save()
        return None

    def deregister(self, node: Node) -> Ending | None:
        """Delete the component's record from the Component Outputs, so the instance holds none of
        it; the run record keeps that it did. Only `no-changes`, which `outputs deregister` ends
        with whether it deleted the record or found none, counts: any other ending, `failed` or a
        wait included, leaves the record."""
        cli = self.planning.cli(node.repository, node.command)
        while (call := cli.run("outputs", "deregister", "--json")).status != NO_CHANGES:
            said = f"{node.component}'s record wasn't deleted: {call.message}"
            stopped = self.renew_outputs(node, "deregister", said, call.sign_in)
            if stopped is not None:
                return stopped
        self.record.data.setdefault("deregistered", []).append(node.component)
        self.record.save()
        return None

    def renew_outputs(
        self, node: Node, action: str, said: str, sign_in: SignIn | None
    ) -> Ending | None:
        """At a terminal, ask about a component's `outputs` call that ended on a sign-in to
        renew, showing it as a step: None to run it again; else how the apply ends."""
        stopped = Ending(ERROR, naming(said, sign_in.command if sign_in is not None else None))
        if not renewing.asks(self.screen, sign_in):
            return stopped
        block = Block(f"{node.component} outputs {action}", self.planning.footer)
        block.finish(ERROR)
        block.timed = False
        renewing.say(block, said, sign_in)
        self.screen.show(block)
        answer = renewing.ask(self.screen, self.record, [(node.id, said)])
        if answer == renewing.RETRIED:
            return None
        if answer == renewing.INTERRUPTED:
            self.interrupted = True
            return interrupted(stopped, (node.id,))
        return stopped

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

    def pipelines_adoption(self) -> Node | None:
        """The step that opens the pipelines repository's Adoption PR, once the walk began to
        apply its component, whose steps before it can hold Dagster's runs."""
        begun = {node.component for node in self.graph.nodes if node.id in self.applied}
        if self.unsettled is not None:
            begun.add(self.unsettled[0].component)
        return next(
            (
                node
                for node in self.graph.nodes
                if node.adoption == adoption.PIPELINES
                and not node.destroy
                and node.component in begun
            ),
            None,
        )

    def short_of(self, node: Node) -> bool:
        """Whether the walk ended before a step was done."""
        return node.id not in self.turned or node.id in self.held

    def may_be_held(self, ending: Ending) -> str | None:
        """What the ending says of Dagster's runs: what starts them again when the apply stopped
        partway, unless the step it stopped at says so itself, or while the pipelines
        repository's Adoption PR is open or couldn't be read."""
        opens = self.pipelines_adoption()
        if opens is not None and self.short_of(opens):
            if "Dagster's runs" in ending.message:
                return None
            return (
                f"{adoption.MAY_BE_HELD} `{self.command}` finishes and the pipelines repository's "
                "Adoption PR, if one is open, is merged and released: run it again soon."
            )
        unread = opens is not None and "adoption_unread" in ending.detail
        held = unread or adoption.may_hold_runs(ending.detail["adoption_prs"])
        return adoption.RELEASE_SOON if held else None

    def adoption_prs(self, ending: Ending, checks: Sequence[Planned]) -> list[str]:
        """What is left of each Adoption PR still outstanding, a line each, unless a check that
        didn't pass, among ``checks``, names it. None is listed when they can't be
        read, which the ending says and which never changes how the apply ended."""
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
        steps reported, and of the pipelines repository's, whose step reports none it left as it
        was. They are read now, since one can be released while the apply runs. An apply that was
        ``interrupted`` starts no process to read them."""
        asked = {item["managed_by"] for item in adoption.reported(self.adoptions)}
        opens = self.pipelines_adoption()
        if opens is not None and not self.short_of(opens):
            asked.add(opens.component)
        if not asked:
            return []
        if interrupted:
            raise KeyboardInterrupt
        with self.screen.busy("Reading the Adoption PRs"):
            return adoption.outstanding(
                adoption.read(self.session.instance, self.planning.copies, asked)
            )

    def ended(self, ending: Ending) -> Ending:
        """The ending: the blocking checks that didn't pass, those that don't block and those that
        flag a fault, each with its count of items and its file, then the Adoption PRs still
        outstanding. While nothing applied, no step is held back and each check ends as the plan's
        report showed it, the report lists them."""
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
        adoptions = self.adoption_prs(ending, [*stopped, *left])
        # "Stopped at" heads the list only when the walk stopped at one of them.
        stopped_at = ending.detail.get("stopped_at")
        heading = STOPPED_AT if stopped_at else BLOCKING_NOT_PASSED
        differs = any(item.shown != self.opening[item.id].shown for item in latest)
        since = self.applied or self.blocked or stopped_at or differs
        if not self.reported or (self._index and since):
            self.screen.lines(self.planning.check_lines(heading, stopped))
            self.screen.lines(self.planning.check_lines(REMAINING, left))
            self.screen.lines(self.planning.check_lines(FLAGGED_BY_CHECKS, flagged(latest)))
        if faults := flagged(latest):
            ending.detail["flagged"] = [item.id for item in faults]
        if left:
            ending.detail["not_passed"] = [item.id for item in left]
        if self.blocked:
            ending.detail["blocked"] = sorted(self.blocked)
        self.screen.section(WAITING_ON, [Text(f"- {line}") for line in adoptions])
        if held := self.may_be_held(ending):
            self.screen.blank()
            self.screen.note(held, "bold orange1")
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
        """One command of a step's component, its block live meanwhile, saying what the component
        says it waits for, such as a workload that restarts."""
        cli = self.planning.cli(node.repository, node.command)

        def heard(event: dict) -> None:
            if event.get("event") == components.PROGRESS:
                block.message = str(event.get("message") or "")

        return self.interruptible(block, lambda: cli.run(*arguments, on_event=heard))

    def interruptible[T](self, block: Block, work: Callable[[], T]) -> T:
        """Run ``work``, which starts a step's process, on its own thread, its block live.

        It waits in short turns so an interrupt is taken at once; on Windows a wait with no
        timeout can't be interrupted. An interrupt leaves the process to end on its own, so its
        result is still returned, with the walk marked interrupted.
        """

        def waited(future: Future[T]) -> T:
            while not wait([future], timeout=components.WAKE_SECONDS).done:
                pass
            return future.result()

        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(work)
            with suppress(KeyboardInterrupt):
                return self.screen.run_live(block, waited, running)
            self.interrupted = True
        return running.result()

    def stop_if_interrupted(self) -> None:
        """End the walk once an interrupt came while a step's process ran."""
        if self.interrupted:
            raise KeyboardInterrupt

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
