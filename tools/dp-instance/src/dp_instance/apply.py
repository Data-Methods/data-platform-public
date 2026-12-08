"""`dp-instance apply`: the platform brought to `main`, as merged on GitHub.

It works in its own copies in `.dp-instance/apply/`, each at `origin/main`, or at the checkout's
`main` for a repository GitHub doesn't have yet. It first plans every step, saving each deploy
step's plan, and applies nothing if that plan ends in error. Then it shows what will change,
asks, and applies each step with its saved plan (`walk.applying`).

However it ends, no saved plan is left in the run's folder, nor one an earlier apply left,
because each holds state and sensitive values. `main` that matches no one release, as an upgrade
merged in part leaves, is refused.

With `--component` it plans and applies that component's steps alone (`one_component`): the
components it left out stay behind `main`. With `--step` it plans and applies one step alone the
same way, and records no applied commit, which only an apply of the whole component records. A
step is named in full, or by its name alone when only one step has it.
"""

from __future__ import annotations

import json

from . import applied, installed, one_component, places, running, runs, targets
from .components import Log
from .instance import listed_components, listed_release
from .manifest import Manifest, published, version_key
from .outcome import CHANGES, ERROR, NO_CHANGES, Result, Stop
from .record import Record, now, runs_folder
from .screen import grouped
from .session import Session
from .walk.applying import APPROVED_DESTROYS, INTERRUPTED, Applying
from .walk.graph import Graph
from .walk.planning import Ending, Planning, discard_saved, end

# The command, as a stop that needs a person names it to run next.
COMMAND = "dp-instance apply"


def check_names_every_repository(session: Session, manifest: Manifest) -> None:
    """Stop when a mapped repository's template isn't in the release `main` records.

    A run never leaves a repository out. When a later published release includes it, preparing
    the next release is the next step.
    """
    unnamed = sorted(key for key in session.instance.components if manifest.repository(key) is None)
    if not unnamed:
        return
    stable = published(manifest.origin)
    release = f"{'' if stable else 'candidate '}Platform {manifest.platform_version}"
    later = "A later Platform Version" if stable else "A later candidate"
    templates, it, they = (
        ("template", "it", "it") if len(unnamed) == 1 else ("templates", "them", "they")
    )
    including = [
        version
        for version, document in (session.releases.documents() if stable else [])
        if version_key(version) > version_key(manifest.platform_version)
        and isinstance(document.get("sources"), dict)
        and any(key in document["sources"] for key in unnamed)
    ]
    upcoming = (
        targets.next_release(session.releases, manifest.platform_version) if including else None
    )
    upgrade = targets.upgrade_said(session.releases, upcoming) if upcoming is not None else ""
    raise Stop(
        "failed",
        f"{release}, which this instance's main records, doesn't include the {templates} of "
        f"{', '.join(unnamed)}, which the map holds; nothing has changed. {later} that includes {it} "
        f"deploys {it}; until then, {they} can't be applied.{upgrade}",
        reason="not-in-release",
        unnamed=unnamed,
    )


def _part_checked(
    planning: Planning,
    outputs: applied.Outputs,
    release: Manifest,
    key: str,
    step: str | None,
    mains: dict[str, str],
) -> tuple[dict, dict[str, str | None]]:
    """What the platform applied, and each component's applied commit, once an apply of one
    component or one step passes its checks: the component is deployed, every component is at
    the Platform Version `main` records, and the step is one its component declares."""
    instance, copies = planning.session.instance, planning.copies
    before, at = applied.checked(outputs, set(listed_components(copies)))
    one_component.check_named(key, release, copies, before, step)
    one_component.refuse_other_version(instance, planning.release, before, copies, mains)
    if step:
        # A name its component doesn't declare, read from that declaration alone.
        planning.node(step)
    return before, at


def _alone(
    session: Session,
    whole: Graph,
    key: str,
    step: str | None,
    at: dict[str, str | None],
    commits: dict[str, str],
) -> tuple[Graph, one_component.Readers]:
    """The graph an apply of one component or one step walks, each component it reads that isn't
    at `main` named, and the record of the components it leaves behind."""
    graph = one_component.steps(whole, key, step)
    what_alone = step or f"{key}'s steps"
    session.screen.note(
        f"Applies {what_alone} alone, against what the components it reads from have published."
    )
    recorded = session.connect().behind()
    for line in one_component.warnings(whole, graph, key, at, commits, recorded):
        session.screen.note(line, "orange1")
    return graph, one_component.Readers(session.connect(), whole, [key], at, commits)


def _left_behind(
    session: Session,
    planning: Planning,
    whole: Graph,
    before: dict,
    mains: dict[str, str],
    readers: one_component.Readers,
    ending: Ending,
) -> None:
    """After an apply of one component: compare its outputs with what they were, say which
    components it left behind an output that changed, in the ending too, and keep in the shared
    record those nothing else shows as pending.

    Outputs that can't be compared, as after an interrupt, leave the components recorded before
    the walk, and a line says so. The ending is otherwise the walk's own.
    """
    screen = session.screen
    component = readers.key
    marked = set(planning.record.data.get("applied_commits") or {})
    try:
        if not readers.began:
            # No step's apply started, so no output changed.
            one_component.settle(session.connect(), marked, {})
            return
        if ending.detail.get("reason") == INTERRUPTED:
            # An interrupted apply starts no process, so none reads them.
            raise Stop("failed", "interrupted")
        try:
            with screen.busy("Reading the Component Outputs"):
                after = applied.attempt(
                    session.instance, planning.release, planning.copies, planning.log
                )
        except KeyboardInterrupt:
            raise Stop("failed", "interrupted") from None
        if after.found is None:
            raise after.stop if after.stop is not None else Stop("failed", "they weren't read")
        left = one_component.behind(whole, readers.keys, before, after.found)
        commits, _ = applied.applied_commits(after.found)
    except Stop as stop:
        why = stop.message.rstrip(".")
        ending.detail["behind_uncompared"] = {"recorded": readers.recorded, "message": why}
        if readers.recorded:
            names, are = _are(readers.recorded)
            screen.blank()
            screen.note(
                f"{names} {are} recorded as behind {component}, whose outputs couldn't be "
                f"compared: {why}.",
                "bold yellow",
            )
        return
    ending.detail["behind"] = left
    if left:
        screen.section(
            f"Behind {component}, whose outputs changed:",
            grouped((key, name) for key, names in left.items() for name in names),
            "bold yellow",
        )
        names, are = _are(list(left))
        ending.message = (
            f"{ending.message} {names} {are} behind {component}, whose outputs changed: "
            "`dp-instance apply` applies every component."
        )
    try:
        readers.keep(marked, one_component.unseen(whole, left, commits, mains))
    except Stop as stop:
        why = stop.message.rstrip(".")
        ending.detail["behind_unrecorded"] = why
        screen.blank()
        screen.note(f"The record of the components behind {component} stays as it was: {why}.")


def _are(names: list[str]) -> tuple[str, str]:
    return one_component.said(names), "is" if len(names) == 1 else "are"


def _settle_whole(session: Session, marked: set[str], finished: bool) -> None:
    """After a whole apply, bring the record `apply --component` keeps up to it: none once it
    finished, else without the components it applied. Best effort: a whole apply ends the same
    whatever becomes of that record."""
    try:
        shared = session.connect()
        if not finished:
            one_component.settle(shared, marked, {})
        elif shared.behind():
            shared.record_behind({})
    except Stop:
        return


def apply(session: Session, component: str | None = None, step: str | None = None) -> Result:
    instance, screen = session.instance, session.screen
    alone = step or component
    # A step named alone, not in full, is found once every component's declaration is read.
    named_alone = step is not None and len(step.split("/")) != 3
    flag = f"--{'step' if step else 'component'} {alone}" if alone else ""
    command = " ".join(part for part in (COMMAND, flag) if part)
    if dropped := runs.drop_earlier_prepared(instance):
        screen.note(dropped)
    screen.reading("Reading the instance's repositories")
    commits, copies = places.mains(instance)
    runs.refuse_earlier(runs.settle_earlier(session, copies, commits), command)
    manifest = targets.manifest_of(session.releases, places.records(copies), session.stored)
    targets.refuse_below(manifest)
    check_names_every_repository(session, manifest)
    record = Record.new(
        runs_folder(instance.state),
        "apply",
        None,
        f"apply: {f'{alone} alone, ' if alone else ''}{targets.title(manifest)}, main",
        manifest_origin=manifest.origin,
        # What `status` names to start a run like it.
        **({"command": command} if alone else {}),
        main=commits,
        started_by={**session.operator, "at": now()},
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    # An apply cut off before its `finally` ran, as by a power cut, can leave its saved plans.
    for run_folder in runs_folder(instance.state).glob("*/"):
        discard_saved(run_folder)
    session.name(record)
    release = listed_release(manifest, copies)
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, manifest, copies, Log(record.log_path))
    runs_now = running.said(instance, session.releases, manifest, outputs, copies, session.stored)
    screen.header(
        instance.key,
        runs_now,
        works_on=running.works_on("Applying main", targets.title(manifest), runs_now),
    )
    session.say_on_lock(runs_now)
    merged = running.merged(instance, manifest, outputs, copies, commits)
    screen.section(running.MERGED, merged.lines())
    screen.run_record(session.relative(record.folder) + "/")
    screen.emit(
        {
            "event": "run",
            "run": record.id,
            "kind": "apply",
            "goal": record.data["goal"],
            "main": commits,
        }
    )

    planning = Planning(session, record, manifest, copies, saving=True, outputs=outputs)
    before: dict = {}
    at: dict[str, str | None] = {}
    if step and named_alone:
        step = planning.node(step).id
    # The one component the apply works on, the step's when it applies one step.
    key = one_component.component_of(step) if step else component
    if key is not None:
        before, at = _part_checked(planning, outputs, release, key, step, commits)
    try:
        places.tidy(instance)
        graph = whole = planning.graph(planning.declarations())
        readers = None
        if key is not None:
            graph, readers = _alone(session, whole, key, step, at, commits)
        planning.open()
        planned = planning.run(graph)
        summary = {
            "run": record.id,
            "dp_instance": installed.version(),
            "at": now(),
            "platform_version": manifest.platform_version,
            "main": commits,
            "status": ERROR if any(item.status == ERROR for item in planned) else CHANGES,
            "steps": [planning.described(item) for item in planned],
            "handoffs": planning.files(planned),
            **merged.describe(),
        }
        record.file("plan.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        if session.options.approve_destroys:
            # Empty until the walk lets a destroy through, so the record says the flag was given.
            record.data[APPROVED_DESTROYS] = []
            record.save()
        walk = Applying(
            planning,
            graph,
            planned,
            command=command,
            auto_approve=session.options.auto_approve,
            approve_destroys=session.options.approve_destroys,
            # An applied commit says the whole component is applied from `main`, which one step
            # isn't.
            marking=step is None,
            # Before the first step applies, the readers recorded as behind what the walk
            # applies, so a walk that stops leaves none unseen. A write that fails stops the walk
            # with nothing more applied.
            before_applying=readers.record if readers is not None else None,
        )
        ending = walk.walk()
        marked = set(record.data.get("applied_commits") or {})
        if readers is None:
            _settle_whole(session, marked, ending.status == NO_CHANGES)
        else:
            ending.detail["component"] = key
            if step:
                ending.detail["step"] = step
            _left_behind(session, planning, whole, before, commits, readers, ending)
        ending.detail.update(merged.describe())
    finally:
        discard_saved(record.folder)
    return end(planning, "apply", ending, planned=False)
