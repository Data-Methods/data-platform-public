"""`dp-instance preflight`: each component's own checks of this workstation, read only.

It runs every component's preflight at once, from `main`'s code or, with `--to` or `--source`, from
the target's templates, against `origin/main` in a set of `plan`'s copies no other command holds.
With a target it first checks that Git has the name and email `prepare` commits with. A target's
templates stay there while a preflight doesn't pass, so running it again builds no environment
again, and go once every one passes. It holds no run lock and works signed out and before the state
account exists; each preflight says what it needs. It writes only its own run record. `foundation
plan` runs Infrastructure's the same way, from the new checkout, before it plans.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from . import active, applied, declaration, gitops, listing, places, targets, template_sources
from .components import Call, Cli, Log, as_finished, built, each
from .instance import enabled_components, listed_components
from .listing import Component, Repository
from .manifest import Manifest
from .outcome import NO_CHANGES, Result, Stop, ended_by, failed
from .record import Record, runs_folder
from .screen import Block, Line, Screen, duration, outcome_style
from .session import Session

PART = "Preflight"
# The labels of a preflight's lines in its `step` event.
FAILURE = "Failure:"
STILL_WAITING = "Still Waiting:"
LOG = "Log:"
READS_AT_ONCE = 4


@dataclass(frozen=True)
class Check:
    """One component's preflight: where it is in the release and what it checks."""

    repository: str
    component: str
    command: str
    description: str

    @property
    def entry(self) -> str:
        return f"{self.repository}/{self.component}/preflight"


def preflight_failures(failures: list[tuple[Check, Call]], total: int) -> str:
    """How many of ``total`` preflights passed, and which failed or wait on a person, in one
    sentence; each one's reason is shown with it, above."""
    failed = [check.component for check, call in failures if not waits(call)]
    waiting = [check.component for check, call in failures if waits(call)]
    said = [f"{total - len(failures)} of {total} preflight{'s' if total != 1 else ''} passed"]
    if failed:
        said.append(f"{_named(failed)} failed")
    if waiting:
        said.append(f"{_named(waiting)} wait{'s' if len(waiting) == 1 else ''} on you")
    return "; ".join(said) + "."


def preflights_passed(total: int) -> str:
    """That all ``total`` preflights passed, in one sentence."""
    return f"Every preflight passed: {total} component{'s' if total != 1 else ''}."


def _named(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def waits(call: Call) -> bool:
    """Whether a preflight waits on something only a person can do, such as renewing a sign-in."""
    return bool(call.waiting.get("command"))


class Preflights:
    """One `preflight` run: its record, the release it checks for and the copies it runs against."""

    def __init__(
        self,
        session: Session,
        record: Record,
        manifest: Manifest,
        copies: dict[str, Path],
        only: Collection[str] | None = None,
    ):
        self.session = session
        self.screen: Screen = session.screen
        self.record = record
        self.manifest = manifest
        self.copies = copies
        self.log = Log(record.log_path)
        self.screen.save_to(self.log.write)
        # The components every `steps` read is told are present.
        self.present = enabled_components(copies)
        # Only the components a walk takes, or those ``only`` names, are checked.
        self.listed = only if only is not None else self.walked(listed_components(copies))
        self.repositories = listing.narrowed(listing.of(copies), self.listed)
        self.sources: dict[str, Path] = {}
        self.started = time.monotonic()

    def walked(self, listed: frozenset[str]) -> frozenset[str]:
        """The listed components a walk takes: each enabled one, and each listed `enabled: false`
        that the Component Outputs still register, which a walk destroys.

        The outputs are read only when a component is listed off, and one that can't be read
        stops nothing, so a workstation that can't reach them is still checked.
        """
        off = listed - self.present
        if not off:
            return listed
        outputs = applied.attempt(self.session.instance, self.copies, self.log)
        registered = applied.registered(outputs.found) if outputs.found is not None else set()
        return frozenset(listed - (off - registered))

    def footer(self) -> str:
        return duration(time.monotonic() - self.started)

    def relative(self, path: Path) -> str:
        return self.session.relative(path)

    def fetch_sources(self, kind: str) -> None:
        """Fetch every repository's target source at once into the set of copies ``kind``, for
        `preflight --to` to run from."""
        instance = self.session.instance
        keys = [repository.key for repository in self.repositories]
        template_sources.check_development_keys(instance, self.manifest, keys)

        def fetch(key: str) -> bool:
            folder = places.preflight_source(instance, kind, key)
            self.sources[key] = folder
            development = template_sources.from_development(self.manifest, key)
            commit = self.manifest.templates[key].commit
            return template_sources.fetch(folder, self.copies[key], commit, development, key)

        block = Block("", self.footer)
        block.message = f"Fetching the target source of {len(keys)} repositories at once"
        self.screen.run_live(block, template_sources.fetch_all, keys, fetch)
        # The target's own components, as its template manifests list them.
        held = listing.of({key: self.sources[key] for key in keys})
        self.repositories = listing.narrowed(held, self.listed)

    def cli(self, repository: str, command: str) -> Cli:
        """A component's CLI against the repository's copy: from the copy's own code, or from
        the target's source."""
        return Cli(
            command,
            self.copies[repository],
            self.log,
            self.sources.get(repository),
            components=self.present,
        )

    def checks(self) -> list[Check]:
        """Each component's preflight, in the release's order, as its declaration names it.

        Each declaration is read from the code that runs the preflight. A target's comes from its
        source, which holds none of the instance's configuration.
        """
        jobs = [
            (repository, component)
            for repository in self.repositories
            for component in repository.components
        ]

        def reader(repository: Repository, command: str) -> Cli:
            source = self.sources.get(repository.key)
            if source is None:
                return Cli(command, self.copies[repository.key], self.log, components=self.present)
            return Cli(command, source, self.log, source, components=self.present)

        def read(
            job: tuple[Repository, Component],
        ) -> tuple[Repository, Component, declaration.Declaration]:
            repository, component = job
            found = declaration.read(reader(repository, component.command))
            if found.key != component.key:
                raise failed(
                    f"{component.command} declares the component {found.key}; the manifest "
                    f"names {component.key}."
                )
            return repository, component, found

        block = Block("", self.footer)
        block.outcome = "reading"
        block.message = f"Reading the steps of {len(jobs)} component{'s' if len(jobs) != 1 else ''}"

        def work() -> list[tuple[Repository, Component, declaration.Declaration]]:
            built([reader(repository, component.command) for repository, component in jobs])
            return each(read, jobs, READS_AT_ONCE)

        return [
            Check(repository.key, component.key, component.command, found.preflight)
            for repository, component, found in self.screen.run_live(block, work)
            if found.preflight
        ]

    def run(self, checks: list[Check], showing: Callable[[], None] | None = None) -> None:
        """Run every preflight at once, each in its own process, recording each as it finishes.

        Once all have finished, each that didn't pass is shown with its reason, in the release's
        order, after ``showing`` shows what comes before them, and the command stops, naming them together. It stops waiting rather than failed
        when one waits on a person, such as for a sign-in.
        """
        if not checks:
            return
        clis = {check.entry: self.cli(check.repository, check.command) for check in checks}
        blocks = {
            check.entry: Block(
                check.component,
                self.footer,
                run=self.record.id,
                entry=check.entry,
                repository=check.repository,
                component=check.component,
            )
            for check in checks
        }
        group = Block("", self.footer)
        group.outcome = "checking"
        finished: dict[str, Call] = {}

        def say() -> None:
            group.message = (
                f"Running {len(checks)} preflight{'s' if len(checks) != 1 else ''} at once: "
                f"{len(finished)} done"
            )

        def check(item: Check) -> tuple[Check, Call]:
            # A preflight reads no Platform Version.
            return item, clis[item.entry].run("preflight", "--json")

        def work() -> None:
            # Each environment the preflights share is built first, so none builds twice at once.
            built(list(clis.values()))
            with ThreadPoolExecutor(max_workers=len(checks)) as pool:
                for future in as_finished([pool.submit(check, item) for item in checks]):
                    item, call = future.result()
                    finished[item.entry] = call
                    self.finish(item, blocks[item.entry], call)
                    say()

        say()
        self.screen.run_live(group, work)
        failures = [
            (item, finished[item.entry])
            for item in checks
            if finished[item.entry].status != NO_CHANGES
        ]
        if not failures:
            return
        if showing is not None:
            showing()
        for item, call in failures:
            self.show(item, blocks[item.entry], call)
        waiting = next(((item, call) for item, call in failures if waits(call)), None)
        stopped, call = waiting or failures[0]
        detail: dict = {"reason": "waiting" if waiting else "preflight"}
        if waiting:
            detail["waiting"] = {
                "entry": stopped.entry,
                "message": call.message,
                "actions": [],
                "command": call.waiting.get("command"),
                "running": [],
            }
        raise Stop(
            "waiting" if waiting else "failed",
            preflight_failures(failures, len(checks)),
            failures=[
                {
                    "entry": item.entry,
                    "component": item.component,
                    "status": call.status,
                    "message": call.message,
                }
                for item, call in failures
            ],
            **detail,
        )

    def finish(self, check: Check, block: Block, call: Call) -> None:
        """Record one preflight as it finishes; its event holds every line of its reason."""
        if call.status == NO_CHANGES:
            outcome = "passed"
        else:
            outcome = "waiting" if waits(call) else "failed"
            for event in call.finished("preflight"):
                for failure in event.get("failures", []):
                    block.add(FAILURE, failure)
            if waits(call):
                block.add(STILL_WAITING, call.message)
            if not block.lines:
                for line in call.excerpt(12):
                    if line.strip() != call.message.strip():
                        block.add("", Text(line, style="red"))
                block.add(LOG, self.relative(self.record.log_path))
        block.finish(outcome)
        block.seconds = call.seconds
        self.record.data["steps"][check.entry] = {
            "status": outcome,
            "seconds": round(call.seconds, 1),
            **({"message": call.message} if outcome != "passed" else {}),
        }
        self.record.save()
        self.screen.emit(block.event())

    def show(self, check: Check, block: Block, call: Call) -> None:
        """Show one preflight that didn't pass: its component and outcome, then why.

        Why is what it names as failing or waiting for, else its message, else the end of its
        output; the rest of its output is in the run's log.
        """
        reasons = [line for line in block.lines if line.label in (FAILURE, STILL_WAITING)]
        if not reasons:
            reasons = (
                [Line(call.message)]
                if call.message.strip()
                else [line for line in block.lines if line.label != LOG]
            )
        self.screen.blank()
        self.screen.print(
            Text.assemble(
                (check.component, "bold"), (f"   {block.outcome}", outcome_style(block.outcome))
            )
        )
        for line in reasons:
            self.screen.print(Text.assemble("- ", line.text))

    def walk(self, kind: str) -> Result:
        """Run each preflight and say how they ended, against the set of copies ``kind``."""
        screen, instance = self.screen, self.session.instance
        # It reads no Component Outputs, so it can check a workstation that can't reach them.
        title = targets.release(self.manifest)
        code = (
            f"the templates of {title}"
            if self.record.data.get("target")
            else f"main's code ({title})"
        )
        screen.header(
            instance.key,
            works_on=(
                "Running each component's checks of this workstation, its sign-in and its access, "
                f"with {code}"
            ),
            listed=targets.sources(self.manifest),
        )
        screen.run_record(self.relative(self.record.folder) + "/")
        unlisted = sorted(key for key in instance.components if key not in self.manifest.templates)
        if unlisted:
            screen.note(f"Not in this release, left as they are: {', '.join(unlisted)}.")
        screen.emit(
            {
                "event": "run",
                "run": self.record.id,
                "kind": "preflight",
                "goal": self.record.data["goal"],
            }
        )
        screen.working()
        try:
            if self.record.data.get("target"):
                # `prepare` commits to build it. First, since it takes a moment and the
                # components' checks take minutes.
                gitops.check_identity(self.copies.values())
                # From the target's own code, so a component new in it is checked too.
                self.fetch_sources(kind)
            checks = self.checks()
            self.run(checks)
        except (Stop, KeyboardInterrupt, OSError) as error:
            return self.stopped(ended_by(error))
        places.remove_own(self.sources.values())
        screen.ended(
            PART,
            time.monotonic() - self.started,
            steps=len(checks),
            run=self.record.id,
        )
        message = preflights_passed(len(checks))
        self.record.complete(NO_CHANGES, message)
        screen.ending(NO_CHANGES, message)
        return Result("preflight", NO_CHANGES, message, detail={"run": self.record.id})

    def stopped(self, stop: Stop) -> Result:
        """The command's result when a stop ends it."""
        reason = stop.detail.get("reason", stop.status)
        self.screen.read()
        detail = {key: value for key, value in stop.detail.items() if key != "reason"}
        self.record.result(stop.ends, stop.message)
        self.record.stop(stop.status, reason, stop.message, **detail)
        self.screen.ending(stop.ends, stop.message)
        return Result.stopped(
            "preflight", stop, {"run": self.record.id, "reason": reason, **detail}
        )


def preflight(
    session: Session,
    to: str | None,
    sources: Mapping[str, str] | None = None,
) -> Result:
    """Every component's preflight, from `main`'s code or a target's, without the run lock or the
    shared state.
    """
    instance = session.instance
    option = f" --to {to}" if to else ""
    if sources:
        option = "".join(f" --source {template}={ref}" for template, ref in sources.items())
    if to == targets.MAIN:
        to, sources = None, targets.at_main(instance.components)
    # A target is read first: one this dp-instance can't read stops before anything is fetched.
    aimed = targets.target(session.releases, to) if to else None
    kind = session.own_set(places.PLAN)
    _, copies = session.mains(kind)
    if sources or aimed is None:
        on, standing = targets.on_main(active.on_main(copies), session.releases)
    if sources:
        # Sources are taken on the manifest `main` is on.
        aimed = template_sources.on_sources(instance, on, places.records(copies), sources)
    if aimed is None:
        manifest = on
        targets.refuse_older(session.releases, standing)
        target = None
        goal = f"preflight: every component's preflight, from Platform {manifest.platform_version}'s main"
    else:
        manifest = aimed
        target, release = targets.label(manifest), targets.title(manifest)
        goal = f"preflight: every component's preflight, from {release}'s templates"
    record = Record.new(
        runs_folder(instance.state),
        "preflight",
        target,
        goal,
        manifest_origin=manifest.origin,
        command=f"dp-instance preflight{option}",
    )
    session.name(record)
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    listed = {key: copies[key] for key in copies if key in manifest.templates}
    return Preflights(session, record, manifest, listed).walk(kind)
