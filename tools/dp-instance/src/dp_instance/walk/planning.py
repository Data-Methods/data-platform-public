"""Planning the platform, for `plan` and for an apply's opening pass, and how a run that walks the
platform ends.

Before any step is planned, the declaration of each component listed in `components.json` is
read from its repository's copy, and one that refuses ends the command. The graph includes the
outputs the platform holds now, so a switched-off step that still has one published is planned.
While the pass runs, the screen is one live line; each step's `step` event and its record are
written in the platform's order. Afterwards `plan`, the initial deployment and the
apply's question show the same report (`Planning.report`): each step with changes, what its plan
changes and its plan's file; each deferred deploy step, under what the plan can't show of them; the
steps counted by outcome; then the checks that didn't pass, those that block first, each with its
count of items and its file, and a destroy's checks deferred with items not passed as things stand,
each with the step it waits behind, so the outside work they need is known before the first
destroy. A pull request's description holds the same lines without the files. Each check that ran writes its file
in the run's `handoffs/`.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path, PureWindowsPath

from rich.text import Text

from .. import applied, clock, components, declaration, gitops, handoffs, listing, transient
from ..components import Cli, Log, built
from ..instance import enabled_components, listed_components, walked
from ..listing import Component, Repository
from ..manifest import Manifest
from ..outcome import (
    CHANGES,
    DEFERRED,
    ERROR,
    NO_CHANGES,
    USAGE,
    Left,
    Result,
    Stop,
    failed,
    naming,
)
from ..record import Record, remove
from ..screen import (
    INDENT,
    Block,
    duration,
    named_line,
    outcome_style,
    said,
)
from ..sequence import Node, order
from ..session import Session
from . import destroying, renewing
from .destroying import destroyable
from .graph import Graph, graph
from .order import ordered
from .plan_pass import (
    BLOCKED,
    FLAGGED,
    HELD,
    NOT_CHECKED,
    NOT_PASSED_BLOCKING,
    NOT_PASSED_NON_BLOCKING,
    NOT_USED,
    PASSED,
    Planned,
    ending,
    named,
    plan_pass,
    step_name,
    step_plan,
    timed,
)

# What names the pass's time.
PART = "Plan"
# The heading over what the changes asked about destroy, replace or revoke, and what a decision
# that names none of them is listed as.
DESTROYS = "These destroy or revoke:"
CANT_SAY = "can't say which"
# The heading over what the changes asked about only ask a person to confirm.
CONFIRMS = "These change nothing and ask you to confirm:"
READS_AT_ONCE = 4
# How a person names a step, as the screen does.
NAME_ONE = "Name one as component/step."


class Planning:
    def __init__(
        self,
        session: Session,
        record: Record,
        manifest: Manifest,
        copies: dict[str, Path],
        *,
        saving: bool = False,
        only: frozenset[str] | None = None,
        published: set[str] | None = None,
        outputs: applied.Outputs | None = None,
    ):
        self.session = session
        self.screen = session.screen
        self.instance = session.instance
        self.record = record
        self.manifest = manifest
        # Every component the mapped repositories hold, and those planned: the components the
        # instance lists, or those ``only`` names.
        self.held = listing.of(copies)
        self.listed = only if only is not None else listed_components(copies)
        # The components every step's command is told are present.
        self.present = enabled_components(copies)
        # The components listed `enabled: false`: one still registered is destroyed after every
        # enabled component's steps, and one that isn't is left out.
        self.off = self.listed - self.present
        self.repositories = (
            listing.narrowed(self.held, only) if only is not None else walked(copies)
        )
        # The outputs the graph takes as published, instead of the Component Outputs, as before
        # the state account holds any; and the Component Outputs, when the command read them.
        self._published = published
        self._outputs = outputs
        # Each repository's copy, which the plan works in instead of the checkout.
        self.copies = copies
        # Whether deploy steps' plans are saved in the run's `plans/`, as an apply needs.
        self.saving = saving
        self.log = Log(record.log_path)
        self.screen.save_to(self.log.write)
        self.started = time.monotonic()
        self._total = 0
        self._shown = 0
        # The place in the walk of the step an apply is at, which the footer counts from once the
        # plan pass is over.
        self._at_step: int | None = None
        # The steps being planned, which the live line names.
        self._running: dict[str, Node] = {}
        # Every component's declaration, once read: finding a step by its name alone reads them
        # before an apply's graph does.
        self._declared: dict[tuple[str, str], declaration.Declaration] | None = None
        # For a destroy: each step left standing that reads what it destroys, with the outputs.
        self.readers: dict[str, list[str]] = {}
        # Whether a person interrupted the question at a sign-in to renew, which the apply takes.
        self.interrupted = False

    def relative(self, path: Path) -> str:
        return self.session.relative(path)

    def in_run(self, path: Path) -> str:
        """A file of the run's folder as the screen shows it, relative to that folder, which the
        run record line names; any other path relative to the instance folder."""
        try:
            return path.resolve().relative_to(self.record.folder.resolve()).as_posix()
        except ValueError:
            return self.relative(path)

    def file_line(self, path: Path) -> Text:
        """A file of the run, which opens where the terminal can."""
        return Text.assemble("- ", handoffs.page_link(self.in_run(path), path))

    def footer(self) -> str:
        """The step the command is at, and the command's time."""
        step = self._shown if self._at_step is None else self._at_step
        progress = f"{step} of {self._total}   " if self._total else ""
        return f"{progress}{duration(time.monotonic() - self.started)}"

    def planning_now(self) -> str:
        """The step the pass is planning first in the platform's order, and how many others."""
        running = sorted(self._running.values(), key=lambda node: node.place)
        if not running:
            return ""
        more = f" and {len(running) - 1} more" if len(running) > 1 else ""
        return f"Planning {named(running[0])}{more}"

    def at(self, node: Node) -> None:
        """Count the footer from the step an apply is at: its place in the platform's order."""
        self._at_step = node.place

    def cli(self, repository: str, command: str) -> Cli:
        return Cli(command, self.copies[repository], self.log, components=self.present)

    # Reading ----------------------------------------------------------------------------

    def declarations(
        self, only: tuple[str, str] | None = None
    ) -> dict[tuple[str, str], declaration.Declaration]:
        """Each component's `steps --json`, read in parallel from its repository's copy.

        ``only`` reads a single component's. The Component Outputs are read first, so a deployed
        component the list leaves out is refused, and one listed `enabled: false` that isn't
        registered is left out. A declaration that refuses ends the command, and so does one for a
        component other than the one its template manifest names.
        """
        if self._declared is not None:
            return {key: found for key, found in self._declared.items() if only in (None, key)}
        self.published()
        jobs = [
            (repository.key, component)
            for repository in self.repositories
            for component in repository.components
            if only in (None, (repository.key, component.key))
            and (component.key not in self.off or component.key in self.registered())
        ]

        def read(
            job: tuple[str, Component],
        ) -> tuple[tuple[str, str], declaration.Declaration]:
            repository, component = job
            found = declaration.read(self.cli(repository, component.command))
            if found.key != component.key:
                raise failed(
                    f"{component.command} declares the component {found.key}; its template manifest "
                    f"names {component.key}."
                )
            return (repository, component.key), found

        block = Block("", self.footer)
        block.message = f"Reading the steps of {len(jobs)} component{'s' if len(jobs) != 1 else ''}"

        def work() -> list[tuple[tuple[str, str], declaration.Declaration]]:
            built([self.cli(repository, component.command) for repository, component in jobs])
            return components.each(read, jobs, READS_AT_ONCE)

        found = dict(self.screen.run_live(block, work))
        if only is None:
            self._declared = found
        return found

    def steps(
        self, declarations: dict[tuple[str, str], declaration.Declaration]
    ) -> tuple[Node, ...]:
        """Every step of the components ``declarations`` holds, in the platform's order."""
        declared = listing.narrowed(self.repositories, {key for _, key in declarations})
        return order(ordered(declared, declarations), declarations)

    def graph(self, declarations: dict[tuple[str, str], declaration.Declaration]) -> Graph:
        """The platform's graph, with the outputs the instance's Component Outputs hold now: every
        enabled component's steps, then the destroys of each component listed `enabled: false`
        that is still registered, newest first."""
        refuse_requiring_off(declarations, self.off)
        steps = self.steps(declarations)
        whole = graph(steps, self.published())
        off = {node.id for node in steps if node.component in self.off}
        if not off:
            return whole
        return destroying.joined(
            whole.part({node.id for node in whole.nodes if node.id not in off}),
            destroying.graph(
                steps,
                whole.edges,
                {node.id for node in steps if node.id in off and destroyable(node)},
            ),
        )

    def registered(self) -> set[str]:
        """The components the Component Outputs record; none before the state account holds any."""
        if self._published is not None:
            return set()
        return applied.registered(self.outputs().taken())

    def refuse_off(self, key: str) -> None:
        """Refuse a component listed `enabled: false` that isn't registered: no walk holds its
        steps."""
        if key in self.off and key not in self.registered():
            raise Stop(
                "failed",
                f"{key} is listed `enabled: false` and isn't registered, so it has no steps to "
                "run. Nothing has changed.",
                reason=USAGE,
            )

    def published(self) -> set[str]:
        """The outputs the instance's Component Outputs hold now, as `<component>/<name>`."""
        if self._published is not None:
            return self._published
        if not self.repositories:
            raise failed(
                "The instance's repositories hold none of the components components.json lists."
            )
        found = self.outputs().taken()
        applied.refuse_unlisted(found, self.held, listed_components(self.copies))
        return applied.published(found)

    def outputs(self) -> applied.Outputs:
        """The Component Outputs, read once."""
        if self._outputs is None:
            block = Block("", self.footer)
            block.message = "Reading the Component Outputs"
            self._outputs = self.screen.run_live(
                block, applied.attempt, self.instance, self.copies, self.log
            )
        return self._outputs

    def node(self, name: str) -> Node:
        """The step named `component/step`, as the screen names it, or `repository/component/step`,
        reading only its component's declaration; or by its name alone when exactly one step of
        the instance has it, reading every one."""
        *path, step = name.split("/")
        if not path:
            declarations = self.declarations()
            matched = [node for node in self.steps(declarations) if node.step.name == name]
            if len(matched) == 1:
                return matched[0]
            if not matched:
                raise no_step(name)
            raise Stop(
                "failed",
                f"Several steps are named {name}: "
                f"{', '.join(step_name(0, node.id) for node in matched)}. {NAME_ONE}",
                reason=USAGE,
                steps=[node.id for node in matched],
            )
        holding = [
            (repository, component)
            for repository in self.repositories
            for component in repository.components
            if path in ([component.key], [repository.key, component.key])
        ]
        for repository, component in holding:
            self.refuse_off(component.key)
            only = Repository(repository.key, (component,))
            nodes = order((only,), self.declarations((repository.key, component.key)))
            found = next((node for node in nodes if node.step.name == step), None)
            if found is not None:
                return found
        raise no_step(name)

    # The pass ---------------------------------------------------------------------------

    def stem(self, node: Node) -> str:
        """The prefix of a step's files in the run's `plans/`: its place, component and name."""
        destroy = "-destroy" if node.destroy else ""
        return f"{node.place:03d}-{node.component}-{node.step.name}{destroy}"

    def saved_plan(self, node: Node) -> Path | None:
        """Where a deploy step's plan is saved, when this pass saves plans; None for a check, but
        one whose destroy deletes something.

        The component writes the plan's record beside it as `<plan>.json`, and a Terraform step's
        plan file at it.
        """
        if not self.saving or not node.deploys:
            return None
        return self.record.file("plans", f"{self.stem(node)}.plan")

    def start(self, node: Node, *, again: bool = False) -> Planned:
        """One step's plan, made in its own process with its own plan file in the run's `plans/`.

        ``again`` plans it in its turn during an apply, with a separate plan file, saving its plan
        where the first one was.
        """
        plan_file = self.record.file("plans", f"{self.stem(node)}{'-again' if again else ''}.txt")
        arguments = [
            "plan",
            "--step",
            node.step.name,
            *(["--destroy"] if node.destroy else []),
            *(["--foundation"] if node.foundation else []),
            "--platform-version",
            self.manifest.platform_version,
            "--json",
            "--plan-file",
            str(plan_file),
        ]
        saved = self.saved_plan(node)
        if saved is not None:
            arguments += ["--saved-plan", str(saved)]
        self._running[node.id] = node
        try:
            call = self.cli(node.repository, node.command).run(*arguments)
        finally:
            self._running.pop(node.id, None)
        return ending(node, call, plan_file)

    def run(self, planned: Graph, *, renewing: bool = False) -> list[Planned]:
        """Plan and record each step in the platform's order, then end the part; their endings.

        When ``renewing``, as an apply's opening plan is, the steps that ended on a sign-in to
        renew are asked about first (`renewed`).
        """
        self._total = len(planned.nodes)

        def work() -> list[Planned]:
            built([self.cli(node.repository, node.command) for node in planned.nodes])
            return plan_pass(planned, self.start, self.show)

        found = self.screen.run_live(self.live(), work)
        if renewing:
            found = self.renewed(planned, found)
        self.close()
        return found

    def live(self) -> Block:
        """The pass's live line, naming what it plans."""
        block = Block("", self.footer)
        block.doing = self.planning_now
        return block

    def renewed(self, planned: Graph, found: list[Planned]) -> list[Planned]:
        """At a terminal, while every step in error ended on a sign-in to renew, show those steps
        and ask once whether to plan them again; their endings once nothing more is asked.

        `r` plans those steps again with every step held behind one of them, taking every other
        step's ending as it is; the new endings replace the old in the record. Ctrl-C at the
        question is `q` that marks the run interrupted.
        """
        while True:
            errors = [item for item in found if item.status == ERROR]
            if not errors or not all(renewing.asks(self.screen, item.sign_in) for item in errors):
                return found
            for item in errors:
                block = self.block(item)
                renewing.say(block, item.message, item.sign_in)
                self.screen.show(block)
            answer = renewing.ask(
                self.screen, self.record, [(item.id, item.message) for item in errors]
            )
            if answer != renewing.RETRIED:
                self.interrupted = answer == renewing.INTERRUPTED
                return found
            again = {item.id for item in errors}
            again |= {
                item.id
                for item in found
                if item.status == HELD and (item.blocked or {}).get("on") in again
            }
            known = {item.id: item for item in found if item.id not in again}
            self._shown -= len(again)
            found = self.screen.run_live(
                self.live(), plan_pass, planned, self.start, self.show, known
            )

    def alone(self, node: Node) -> Planned:
        """Plan one step alone, as things stand, ignoring what the steps it depends on would do."""
        self._total = 1
        node = replace(node, place=1)
        block = Block("", self.footer)
        block.message = f"Planning {named(node)}"
        found = self.screen.run_live(block, partial(timed, partial(self.start, node), 0.0))
        self.show(found)
        self.close()
        return found

    # What is recorded -------------------------------------------------------------------

    def open(self) -> None:
        """Start the pass's time."""
        self.screen.begin(PART)

    def described(self, planned: Planned) -> dict:
        """A step's ending as the run's record and `plan.json` hold it, with its place in the
        run's walk, by which `status` names it."""
        plan_file = self.relative(planned.plan_file) if planned.plan_file else None
        return {**planned.describe(), "place": planned.node.place, "plan_file": plan_file}

    def show(self, planned: Planned) -> None:
        """Record one step and write its event, once it and every step before it has ended; the
        plan's report shows it afterwards."""
        self._shown += 1
        self.write_file(planned)
        self.record.data["steps"][planned.id] = self.described(planned)
        self.record.save()
        self.screen.emit(self.block(planned).event())

    def block(self, planned: Planned) -> Block:
        """A step's block, which its event is written from."""
        node = planned.node
        block = Block(
            named(node),
            self.footer,
            run=self.record.id,
            entry=node.id,
            repository=node.repository,
            component=node.component,
            step=node.step.name,
            type=node.step.type,
        )
        block.finish(said_outcome(planned), planned.shown)
        block.seconds = planned.seconds
        if planned.status == ERROR:
            block.add("Failure:", planned.message or "it ended in error without saying why")
            block.add("Log:", self.relative(self.record.log_path))
        if planned.status == DEFERRED:
            block.add("Deferred:", planned.waits)
        said = step_plan(planned.decisions, planned.summary)
        if said and planned.status in (CHANGES, DEFERRED):
            block.add("Step Plan:", said)
        if planned.plan_file is not None and planned.decisions:
            block.add("Plan File:", self.relative(planned.plan_file))
        check_rows(block, planned, self.check_file(planned), self.in_run)
        described = self.described(planned)
        block.detail = {
            key: described[key]
            for key in (
                "summary",
                "decisions",
                "stale_outputs",
                "deferred",
                "blocked",
                "message",
                "items",
            )
        }
        block.detail["plan_file"] = described["plan_file"]
        if not planned.started:
            block.detail["started"] = False
        return block

    def close(self) -> None:
        """End the part, timing it."""
        self.screen.end(steps=self._shown)

    # Check files ------------------------------------------------------------------------

    def check_file(self, planned: Planned) -> Path | None:
        """Where a check's file is in the run's `handoffs/`, once it is written."""
        found = handoffs.path(self.record.folder / "handoffs", planned)
        return found if planned.node.step.check and found.is_file() else None

    def write_file(self, planned: Planned) -> Path | None:
        """Write a check's file, when it ran items."""
        return handoffs.write(self.record.folder / "handoffs", planned)

    def files(self, found: Iterable[Planned]) -> dict[str, str]:
        """Each check's file written, by the check's step, as the run's result names it."""
        return {
            item.id: self.relative(path)
            for item in found
            if (path := self.check_file(item)) is not None
        }

    # The report ------------------------------------------------------------------------

    def change_lines(self, item: Planned, *, posted: bool = False) -> list[Text]:
        """A step whose plan changes something: its name, what its plan changes and the file that
        holds its plan; ``posted`` leaves out the file and wraps nothing."""
        said = step_plan(item.decisions, item.summary) or ""
        lines = [Text(named(item.node), style="bold")]
        lines += [
            Text(line) for line in (posted_words(said) if posted else self.screen.wrapped(said))
        ]
        if item.plan_file is not None and not posted:
            lines.append(self.file_line(item.plan_file))
        return lines

    def check_lines(
        self, title: str, found: Iterable[Planned], *, posted: bool = False
    ) -> list[Text]:
        """``title``, then each check as its block shows it, without its time: its name with how
        it ended, its count of items and its file, unless ``posted``; a gap before each."""
        checks = list(found)
        if not checks:
            return []
        lines = [Text(), Text(title, style=f"bold {outcome_style(str(checks[0].shown))}")]
        for item in checks:
            lines += [Text(), named_line(named(item.node), shown=item.shown)]
            lines.append(Text(f"- {handoffs.counted(item)}"))
            file = self.check_file(item)
            if file is not None and not posted:
                lines.append(self.file_line(file))
        return lines

    def report_lines(
        self, found: Sequence[Planned], *, posted: bool = False, destroying: bool = False
    ) -> list[Text]:
        """The plan as `plan`, the initial deployment and the apply's question show it, an empty
        line a gap: each step whose plan changes something, each deferred deploy step, the steps
        counted by outcome, the checks that didn't pass, those that block first, those that flag a
        fault, then the checks a
        destroy planned ahead of their turn (`waiting_lines`). ``posted`` is how a pull request's
        description holds it: no file of the run, nothing wrapped. ``destroying`` is a destroy
        command's, whose every step destroys, so it doesn't warn that a deferred one may."""
        lines: list[Text] = []
        changes = planned_changes(found)
        if changes:
            lines.append(Text(CHANGE_DETAILS))
        for item in changes:
            lines += [Text(), *self.change_lines(item, posted=posted)]
        deferred = deferred_steps(found)
        if deferred:
            lines += [Text(), Text(DEFERRED_STEPS)]
            if not destroying:
                by_flag = self.session.options.approve_destroys
                lines += [Text(MAY_DESTROY), Text(APPROVED_IN_TURN if by_flag else ASKED_IN_TURN)]
        lines += [Text(f"- {named(item.node)}") for item in deferred]
        lines += [Text(), Text(PLAN_SUMMARY)]
        lines += [Text(line, style=style) for line, style in tallied(found)]
        lines += self.check_lines(BLOCKING_NOT_PASSED, blocking(found), posted=posted)
        lines += self.check_lines(REMAINING, remaining(found), posted=posted)
        lines += self.check_lines(FLAGGED_BY_CHECKS, flagged(found), posted=posted)
        lines += self.waiting_lines(found, posted=posted)
        return lines

    def waiting_lines(self, found: Iterable[Planned], *, posted: bool = False) -> list[Text]:
        """Each deferred check a destroy planned ahead that has items not passed as things stand,
        or whose plan found none and says why: its name, its count of items or that reason, the
        step it waits behind, that its work waits until it stops the run, and its file or the run
        log, unless ``posted``; a gap before each."""
        checks = [
            item
            for item in found
            if item.status == DEFERRED and item.started and (item.found or item.message)
        ]
        if not checks:
            return []
        lines = [Text(), Text(DEFERRED_NOT_PASSED, style="bold")]
        for item in checks:
            lines += [Text(), Text(named(item.node), style="bold")]
            if item.message:
                lines.append(Text(f"- couldn't be planned ahead: {item.message}"))
                if not posted:
                    lines.append(Text(f"- its output is in {self.relative(self.record.log_path)}"))
            else:
                lines.append(Text(f"- {handoffs.counted(item)}"))
            lines.append(Text(f"- {item.waits}"))
            lines.append(Text(f"- {KEEP_UNTIL_STOPPED}"))
            file = self.check_file(item)
            if file is not None and not posted:
                lines.append(self.file_line(file))
        return lines

    def report(self, found: Sequence[Planned], *, destroying: bool = False) -> None:
        """Show the plan, a destroy command's when ``destroying``."""
        self.screen.blank()
        self.screen.lines(self.report_lines(found, destroying=destroying))

    def posted_report(self, found: Sequence[Planned]) -> str:
        """The plan as a pull request's description holds it."""
        lines = [line.plain for line in self.report_lines(found, posted=True)]
        return "\n".join(lines).strip("\n")


def refuse_requiring_off(
    declarations: dict[tuple[str, str], declaration.Declaration], off: frozenset[str]
) -> None:
    """Refuse an enabled component that requires one listed `enabled: false`, which is destroyed
    after it applies."""
    for (_, key), declared in sorted(declarations.items()):
        if key in off:
            continue
        for needed in sorted(declared.required & off):
            raise failed(
                f"{key} requires {needed}: set it to `enabled: false` too, or keep {needed} "
                "enabled."
            )


def no_step(name: str) -> Stop:
    """The usage error for a name that is no step's."""
    return Stop("failed", f"No step is named {name}. {NAME_ONE}", reason=USAGE)


# What Terraform writes where it runs when it can't save the state it changed.
UNSAVED_STATE = "errored.tfstate"
# How long after a run last wrote its log no Terraform of it still works, in seconds.
IDLE_SECONDS = 24 * 3600


def discard_saved(folder: Path) -> None:
    """Remove every saved plan and its record left in a run's `plans/`.

    A plan holds state and sensitive values. A step's apply removes the plan it took; this removes
    the rest, such as one with nothing to change or one never applied.
    """
    for pattern in ("*.plan", "*.plan.json"):
        for path in (folder / "plans").glob(pattern):
            remove(path)


def discard_plans(folder: Path) -> None:
    """Remove, as a run ends, its saved plans and the copy each destroy was planned in."""
    discard_saved(folder)
    for copy in (folder / "plans").glob("*.destroy"):
        _discard_copy(copy)


def discard_left(runs: Path) -> None:
    """Remove, as a run starts, what earlier ones cut off before they ended left: their saved plans,
    and the copy a destroy was planned in once its run wrote nothing for a day, since another run's
    Terraform may still work in one."""
    for folder in runs.glob("*/"):
        discard_saved(folder)
        for copy in (folder / "plans").glob("*.destroy"):
            written = max(
                path.stat().st_mtime for path in (copy, folder / "log.txt") if path.exists()
            )
            _discard_copy(copy, idle=clock.now() - written >= IDLE_SECONDS)


def _discard_copy(copy: Path, *, idle: bool = True) -> None:
    """Remove the copy a destroy was planned in, when ``idle``; one that holds a state Terraform
    couldn't save stays, and a line says how to push it, since nothing else holds what that destroy
    changed."""
    unsaved = next(copy.rglob(UNSAVED_STATE), None)
    if unsaved is not None:
        transient.say(
            "Terraform was stopped before it saved the state a destroy changed. Push it: `terraform "
            f'"-chdir={unsaved.parent.as_posix()}" state push {UNSAVED_STATE}`. Then remove {copy}.'
        )
    elif idle:
        with suppress(OSError):
            gitops.remove(copy)


# The headings of the plan's report, and of the lists of checks a run ends with.
CHANGE_DETAILS = "Step Change Details:"
DEFERRED_STEPS = "Deferred Steps, planned in their turn:"
MAY_DESTROY = "Deferred steps can destroy or replace things this plan can't show yet."
ASKED_IN_TURN = "The apply asks about each destroy in its turn."
APPROVED_IN_TURN = "--approve-destroys approves each destroy its step names, in its turn."
PLAN_SUMMARY = "Plan Summary:"
STOPPED_AT = "Stopped at a blocking check:"
BLOCKING_NOT_PASSED = "Blocking checks not passed:"
REMAINING = "Remaining items from non-blocking check failures:"
FLAGGED_BY_CHECKS = "Flagged by checks, holding nothing back:"
DEFERRED_NOT_PASSED = "Deferred checks, not passed as things stand, due in their turn:"
READERS = "Left standing, these read what it destroys:"
# The destroys before a deferred check may still need what it removes.
KEEP_UNTIL_STOPPED = "keep until this check stops the run"


def posted_words(text: str) -> list[str]:
    """A component's words as a pull request holds them: their first line, a whole fact, the home
    folder as `~`."""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    home = str(Path.home())
    for form in sorted({home, PureWindowsPath(home).as_posix()} if "\\" in home else {home}):
        line = line.replace(form, "~")
    return [f"- {line}"] if line else []


def check_rows(
    block: Block, planned: Planned, file: Path | None, shown_as: Callable[[Path], str]
) -> None:
    """A check's count of items and its file, below its line; a check switched off says it is
    not used."""
    if not planned.node.step.check or not planned.enabled:
        return
    if planned.items:
        line = block.add("Items:", handoffs.counted(planned))
        block.say(Text(line.plain))
    if file is not None:
        block.add("Check File:", shown_as(file))
        block.say(handoffs.page_link(shown_as(file), file))


def said_outcome(planned: Planned) -> str:
    """How a step's event names its ending: a check switched off is `not used`, one that flags a
    fault `flagged`, and one that passed with an item nothing checks `not checked`."""
    if planned.node.step.check and not planned.enabled:
        return NOT_USED
    if planned.shown == FLAGGED:
        return FLAGGED
    if planned.unchecked:
        return NOT_CHECKED
    return planned.status


# The summary --------------------------------------------------------------------------------


def counted(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def destroys(decision: dict) -> bool:
    """Whether a decision destroys or replaces anything.

    A decision without counts that doesn't say it destroys nothing, or that it only asks a person
    to confirm something, is treated as destroying, so `--auto-approve` never covers it.
    """
    if decision.get("destroys") is True:
        return True
    counts = decision.get("counts")
    if counts is None:
        return decision.get("destroys") is not False and decision.get("confirms") is not True
    return bool(counts.get("destroy") or counts.get("replace"))


def confirms(decision: dict) -> bool:
    """Whether a decision changes nothing and only asks a person to confirm something, which no
    flag and no earlier yes answers."""
    return decision.get("confirms") is True and not destroys(decision)


def confirmations(found: Iterable[Planned]) -> list[tuple[str, str]]:
    """What the steps' decisions ask a person to confirm, beside its step."""
    return [
        (named(item.node), str(decision.get("summary")))
        for item in found
        for decision in item.decisions
        if confirms(decision)
    ]


def destroyed(found: Iterable[Planned]) -> list[tuple[str, str]]:
    """Each thing the steps' decisions destroy, replace or revoke, beside its step; a decision
    that destroys and names nothing is listed once, as one that can't say which."""
    rows: list[tuple[str, str]] = []
    for item in found:
        for decision in item.decisions:
            if not destroys(decision):
                continue
            for name in decision.get("destroyed") or [CANT_SAY]:
                if (row := (named(item.node), str(name))) not in rows:
                    rows.append(row)
    return rows


def failures(errors: Sequence[Planned]) -> str:
    """Why the steps in error failed, a sentence for each reason, which names every step it
    stopped."""
    reasons: dict[str, list[str]] = {}
    for item in errors:
        reason = (item.message or "it said nothing").rstrip(".")
        reasons.setdefault(reason, []).append(named(item.node))
    return " ".join(f"{', '.join(steps)} failed: {reason}." for reason, steps in reasons.items())


def in_log(log: str) -> str:
    """Where what a failed step printed is. A tool's own error may not be there: the engine
    keeps back output that could hold a secret."""
    return f"What the step printed is in {log}."


def checks_said(found: Sequence[Planned]) -> list[str]:
    """The checks that didn't pass and those that flag a fault, counted as the summary counts
    them, as in `2 checks not passed, blocking`."""
    return [
        f"{counted(number, 'check', 'checks')} {words}"
        for words in (NOT_PASSED_BLOCKING, NOT_PASSED_NON_BLOCKING, FLAGGED)
        if (number := sum(item.shown == words for item in found))
    ]


def left_said(found: Iterable[Planned]) -> str:
    """What a plan leaves, in a sentence: the steps with changes, the deploy steps deferred, as
    the Deferred Steps list names them, the steps blocked and the checks that didn't pass, as the
    summary counts them, as in `4 steps with changes; 7 deferred.`; a plan that leaves only
    checks deferred counts those, beside any that didn't pass and don't block."""
    items = list(found)
    changes = sum(item.status == CHANGES for item in items)
    deferred = len(deferred_steps(items))
    blocked = sum(item.status == BLOCKED for item in items)
    said = []
    if changes:
        said.append(counted(changes, "step with changes", "steps with changes"))
    if deferred:
        said.append(
            f"{deferred} deferred" if said else counted(deferred, "step", "steps") + " deferred"
        )
    if blocked:
        said.append(
            f"{blocked} blocked" if said else counted(blocked, "step", "steps") + " blocked"
        )
    waiting = sum(item.status == DEFERRED for item in items)
    if waiting and not said and not blocking(items):
        said.append(counted(waiting, "check", "checks") + " deferred")
    said += checks_said(items)
    return f"{'; '.join(said)}." if said else ""


# The outcomes a plan's steps end in, in the order its summary counts them, and the words it
# counts them in.
OUTCOMES = (
    CHANGES,
    DEFERRED,
    BLOCKED,
    HELD,
    NO_CHANGES,
    PASSED,
    NOT_CHECKED,
    FLAGGED,
    NOT_PASSED_BLOCKING,
    NOT_PASSED_NON_BLOCKING,
    NOT_USED,
    ERROR,
)
COUNTED = {
    CHANGES: "with changes",
    NO_CHANGES: "with no changes",
    NOT_PASSED_BLOCKING: NOT_PASSED_BLOCKING,
    NOT_PASSED_NON_BLOCKING: NOT_PASSED_NON_BLOCKING,
}


def tallied(found: Sequence[Planned]) -> list[tuple[str, str]]:
    """A plan's summary, each line with its colour: its steps counted by kind, then each kind's
    steps counted by outcome, in the words a step's line says them, the numbers aligned; an
    empty line is a gap."""
    deploys = [item for item in found if not item.node.step.check]
    checks = [item for item in found if item.node.step.check]
    lines = [
        (
            f"Planned {counted(len(found), 'step', 'steps')}: "
            f"{counted(len(deploys), 'deploy step', 'deploy steps')}, "
            f"{counted(len(checks), 'check', 'checks')}.",
            "bold",
        )
    ]
    width = len(str(len(found)))
    for title, items in (("Deploy steps:", deploys), ("Checks:", checks)):
        counts = Counter(item.counted for item in items)
        if not counts:
            continue
        lines += [("", ""), (title, "")]
        lines += [
            (
                f"{INDENT}{counts[status]:>{width}}  {COUNTED.get(status, said(status))}",
                outcome_style(status),
            )
            for status in OUTCOMES
            if counts[status]
        ]
    return lines


def planned_changes(found: Iterable[Planned]) -> list[Planned]:
    """The steps whose plans change something. A deferred step is left for its turn, so its plan
    isn't one of them."""
    return [item for item in found if item.status == CHANGES]


def deferred_steps(found: Iterable[Planned]) -> list[Planned]:
    """The deploy steps deferred behind a step upstream of them, planned in their turn."""
    return [item for item in found if item.status == DEFERRED and item.node.deploys]


def asked(found: Iterable[Planned]) -> list[Planned]:
    """The steps the opening question covers, each once: each step whose plan changes something,
    then each other deferred deploy step."""
    changes = planned_changes(found)
    return [*changes, *(item for item in deferred_steps(found) if item not in changes)]


def opening_question(steps: Sequence[Planned]) -> str:
    """The opening question, counting the steps listed above it and how many are deferred."""
    deferred = sum(item.status == DEFERRED for item in steps)
    if len(steps) == 1:
        return "Apply the deferred step above?" if deferred else "Apply the step above?"
    if deferred == len(steps):
        return f"Apply the {len(steps)} deferred steps above?"
    if deferred:
        return f"Apply the {len(steps)} steps above, {deferred} of them deferred?"
    return f"Apply the {len(steps)} steps above?"


def blocking(found: Iterable[Planned]) -> list[Planned]:
    """The checks that block and didn't pass."""
    return [item for item in found if item.blocks]


def remaining(found: Iterable[Planned]) -> list[Planned]:
    """The checks that don't block and didn't pass."""
    return [item for item in found if item.shown == NOT_PASSED_NON_BLOCKING]


def flagged(found: Iterable[Planned]) -> list[Planned]:
    """The checks that passed and flag a fault."""
    return [item for item in found if item.shown == FLAGGED]


# How a run ends -----------------------------------------------------------------------------


@dataclass
class Ending:
    """How a run that walks the platform ends: its status, its line and what it leaves."""

    status: str
    message: str
    left: tuple[Left, ...] = ()
    detail: dict = field(default_factory=dict)


def planned_ending(found: Sequence[Planned], log: str, of: str = "") -> Ending:
    """How a plan ends: in error naming each step in error and ``log``, the run's log; with
    changes naming what it leaves and, with a step deferred, what it can't show; or with no changes, in the steps ``of`` one component when
    it planned no other's."""
    errors = [item for item in found if item.status == ERROR]
    if errors:
        command = next(
            (item.sign_in.command for item in errors if item.sign_in and item.sign_in.command),
            None,
        )
        return Ending(
            ERROR,
            naming(f"{failures(errors)} {in_log(log)}", command),
            (),
            {"errors": [{"entry": item.id, "message": item.message} for item in errors]},
        )
    left = tuple(outstanding for item in found if (outstanding := item.left()) is not None)
    if left:
        unseen = f" {MAY_DESTROY} {ASKED_IN_TURN}" if deferred_steps(found) else ""
        return Ending(CHANGES, f"{left_said(found)}{unseen}", left)
    said = [f"No changes in {counted(len(found), 'step', 'steps')}{of}", *checks_said(found)]
    return Ending(NO_CHANGES, f"{'; '.join(said)}.")


def end(planning: Planning, command: str, ending: Ending, *, planned: bool) -> Result:
    """Keep how a run ended in its record, say it, and return the command's result.

    A plan, ``planned``, is complete once it has planned, whatever it found, and says only an
    error, since its report says the rest; an apply is complete only when nothing is left. An
    apply's record lists the steps it applied, whichever way it ended, the check it stopped at and
    those it went past.
    """
    record = planning.record
    kept = ("applied", "stopped_at", "went_past")
    steps = {key: ending.detail[key] for key in kept if key in ending.detail}
    if ending.status == NO_CHANGES or (planned and ending.status == CHANGES):
        record.complete(ending.status, ending.message, **steps)
    else:
        record.result(ending.status, ending.message, **steps)
        reason = ending.detail.get("reason", ending.status)
        record.stop("failed" if ending.status == ERROR else "waiting", reason, ending.message)
    if not planned or ending.status == ERROR:
        planning.screen.ending(ending.status, ending.message)
    return Result(
        command, ending.status, ending.message, {**ending.detail, "run": record.id}, ending.left
    )
