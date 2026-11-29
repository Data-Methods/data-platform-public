"""`dp-instance prepare`: build a change in dp-instance's own copies of the repositories.

With `--and-open` it also pushes the change and opens its pull requests, and with `--update-open`
it adds your commits to the instance's open change. Nothing else changes: no step runs, nothing
is planned and nothing changes in the cloud. The change is a Configuration Change, from the
commits on your branch, or an upgrade to a Platform Version; `preparing` builds it.

An instance has one open change, kept in its shared state, so `prepare` refuses before the state
account exists. A plain `prepare` beside it builds your own change and says so; `--and-open` then
leaves yours local, and `--update-open` adds to the open change, keeping its kind and target. A
prepare of another change replaces the local change and says so. The local change is built again
every time, and a stopped prepare isn't resumed.

A Configuration Change builds on `main`, even while `main` holds merged work no apply has
applied, and so does an upgrade within the Platform Version `main` records: a candidate of it or
a fix release. An upgrade to another Platform Version waits for that apply. On an instance at a
release this dp-instance only upgrades from, only an upgrade is prepared, and the only code of
that release it runs is `outputs aggregate` and each component's `repo adoption --json`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeGuard

from . import adoption, applied, github, gitops, places, prepared, record, running, targets
from .instance import SourceRecord, listed_components, listed_release
from .manifest import Manifest, family, parse, published
from .outcome import NO_CHANGES, Result, Stop
from .preparing import AND_OPEN, UPDATE_OPEN, UPGRADE_TO, Preparing, Read
from .record import Record, now
from .runs import (
    OPEN,
    author,
    open_change,
    partly_merged,
    refuse_partly_merged,
    settled,
    upgrade_manifest,
)
from .session import Session

CHANGE = prepared.CHANGE
CONFIGURATION = "Configuration change"
NOTHING = "Nothing to prepare: no edits, and no newer Platform Version is published."
CANCEL = ("q", "cancel")


@dataclass(frozen=True)
class _Standing:
    """What a prepare reads before it takes a change."""

    found: dict | None
    states: dict[str, str]
    open_now: bool
    commits: dict[str, str]
    copies: dict[str, Path]
    written: prepared.Prepared | None
    here: prepared.Prepared | None
    recorded: dict[str, SourceRecord]
    given: tuple[Manifest, ...]
    current: targets.Current | None
    # The Component Outputs, read once, and what the platform runs, as the header says it.
    outputs: applied.Outputs
    runs: str
    # What is merged and not applied.
    merged: running.Merged

    def read(self) -> Read:
        return Read(self.found, self.states, self.commits, self.outputs, self.merged)


@dataclass(frozen=True)
class _Change:
    """The change a prepare builds and what its run records of it."""

    kind: str
    target: str | None
    title: str
    manifest: Manifest
    change: str
    channel: str
    goal: str
    command: str
    # What the header says the prepare does, before the branch it names.
    said: str
    # An upgrade's start: its Platform Version, and the release as its pull requests name it.
    start: str | None = None
    starts_at: str | None = None


# What a prepare refuses -------------------------------------------------------------------


def _check_applied(
    session: Session, manifest: Manifest, target: Manifest, standing: _Standing
) -> None:
    """Refuse an upgrade to another Platform Version until `apply` has brought the platform to
    `main`.

    What the platform applied is read whole, and an unreadable state refuses. A deployed component
    that `components.json` doesn't list refuses too.
    """
    copies = standing.copies
    if not any(item.key in copies for item in manifest.order):
        return
    listed = listed_components(copies)
    included = {
        component.key
        for repository in manifest.listed(listed).order
        if repository.key in copies
        for component in repository.components
    }
    found, last = applied.checked(standing.outputs, included)
    applied.refuse_unlisted(found, manifest, listed)
    if family(target.platform_version) == family(manifest.platform_version):
        # Only the migrate units that cross into another Platform Version read what the platform
        # applied, so within one an upgrade can take the fix for a walk a defect stopped.
        return
    ahead = applied.pending(session.instance, found, last, standing.commits)
    if not ahead:
        return
    comes_first = "dp-instance apply comes first"
    older = ""
    if manifest.older:
        # This dp-instance can't run an older release's apply; one that runs the release can.
        comes_first = (
            f"the apply of a dp-instance that runs Platform {manifest.platform_version} comes first"
        )
        runner = (
            session.releases.runner(manifest.platform_version)
            if published(manifest.origin)
            else None
        )
        older = (
            f" `dp-instance self update --to {runner}` installs it."
            if runner
            else targets.candidate_said(manifest)
        )
    raise Stop(
        "failed",
        f"main is ahead of what the platform applied for {', '.join(ahead)}: an upgrade to another "
        f"Platform Version starts from what the platform runs, so {comes_first}; nothing has "
        f"changed.{older}",
        reason="apply-pending",
        pending=ahead,
    )


def _check_mains(standing: _Standing) -> None:
    """Refuse an upgrade while a mapped repository, such as a joining component's, has no `main`
    on GitHub to upgrade."""
    absent = [key for key, copy in standing.copies.items() if not places.fetched_before(copy)]
    if not absent:
        return
    has, its = ("has", "its") if len(absent) == 1 else ("have", "their")
    raise Stop(
        "failed",
        f"{', '.join(absent)} {has} no main on GitHub yet, which an upgrade starts from. Apply the change "
        f"that adds it first, or revert {its} entry, move {its} checkout out of the instance folder and "
        "run `dp-instance setup`. Nothing has changed.",
        reason="no-main",
        repositories=absent,
    )


def _check_under_way(session: Session, change: _Change) -> None:
    """Refuse while a checkout whose commits the prepare takes is in the middle of a rebase, merge,
    cherry-pick or revert, since its branch then holds only part of them."""
    found = {
        item.key: operation
        for item in change.manifest.order
        if item.key in session.instance.components
        and (operation := gitops.under_way(session.instance.components[item.key].path))
    }
    if not found:
        return
    listed = "\n".join(f"- {key}: {operation}" for key, operation in found.items())
    raise Stop(
        "failed",
        f"These checkouts are in the middle of something:\n{listed}\n\nFinish or abort each, then run "
        f"`{change.command}` again. Nothing has changed.",
        reason="in-progress",
        in_progress=found,
    )


def _check_adoption(session: Session, manifest: Manifest, standing: _Standing) -> None:
    """Refuse an upgrade until each Managed Repository's Adoption PR from the previous upgrade is
    released, or while one can't be read.

    Only a component the Component Outputs record is asked: one not deployed yet has no Managed
    Repository.
    """
    copies = standing.copies
    try:
        deployed = (
            applied.registered(standing.outputs.taken())
            if any(item.key in copies for item in manifest.order)
            else None
        )
        found = adoption.read(session.instance, manifest, copies, deployed)
    except Stop as stop:
        raise Stop(
            "failed",
            f"Each Managed Repository's Adoption PR couldn't be read now: {stop.message} An upgrade is "
            "prepared only once each is released; nothing has changed.",
            reason="adoption-unread",
        ) from None
    left = adoption.outstanding(found)
    if not left:
        return
    raise Stop(
        "failed",
        "An upgrade is prepared only once each Managed Repository's Adoption PR from the previous one is "
        "released, and "
        + "; ".join(f"{item['repository']}'s {item['url']} is {item['state']}" for item in left)
        + ". One that can't pass its checks can be closed: the next apply opens it again. Nothing has "
        "changed; Configuration Changes go on meanwhile.",
        reason="adoption",
        adoption_prs=left,
    )


# What a bare prepare asks at a terminal ---------------------------------------------------


def _edits_said(found: dict[str, tuple[list[str], int]]) -> str:
    files = sum(len(names) for names, _ in found.values())
    commits = sum(ahead for _, ahead in found.values())
    return ", ".join(
        part
        for part in (
            f"{files} file{'s' if files != 1 else ''}" if files else "",
            f"{commits} commit{'s' if commits != 1 else ''}" if commits else "",
        )
        if part
    )


def _pick_upgrade(session: Session, first: list[tuple[str, str]], others: list[str]) -> str | None:
    """The Platform Version the person picks from those the required stops allow, or None when
    they cancel."""
    shown = [(version, f"{version} ({said})") for version, said in first]
    if others:
        shown.append(("", "Other"))
    keys = {str(index): item for index, item in enumerate(shown, 1)}
    choices = [*((key, label) for key, (_, label) in keys.items()), CANCEL]
    answer = session.screen.menu("Upgrade to which Platform Version?", choices)
    if answer == CANCEL[0]:
        return None
    if keys[answer][0]:
        return keys[answer][0]
    versions = {str(index): version for index, version in enumerate(others, 1)}
    answer = session.screen.menu("Which Platform Version?", [*versions.items(), CANCEL])
    return None if answer == CANCEL[0] else versions[answer]


def _ask_intent(
    session: Session, current: targets.Current | None, commits: dict[str, str]
) -> tuple[bool, str | None]:
    """Ask at a terminal what a bare `prepare` is for, before any run starts: whether to go on,
    and the Platform Version for an upgrade."""
    found = places.edits(session.instance, commits)
    first, others = targets.upgrades(session.releases, current) if current is not None else ([], [])
    choices = []
    if found:
        choices.append(("edits", f"Config Edits ({_edits_said(found)})"))
    if first or others:
        choices.append(("upgrade", "Upgrade Platform"))
    if not choices:
        session.screen.read()
        session.screen.blank()
        session.screen.note(NOTHING, "bold green")
        return False, None
    keys = {str(index): item[0] for index, item in enumerate(choices, 1)}
    answer = session.screen.menu(
        "What do you want to prepare?",
        [*((str(index), item[1]) for index, item in enumerate(choices, 1)), CANCEL],
    )
    if answer == CANCEL[0]:
        return False, None
    if keys[answer] == "edits":
        return True, None
    version = _pick_upgrade(session, first, others)
    return version is not None, version


def _ask_local(session: Session, here: prepared.Prepared, commits: dict[str, str]) -> str | None:
    """Ask at a terminal whether to build the local upgrade again or drop it for config edits; None
    when they cancel."""
    found = places.edits(session.instance, commits)
    edits = f"Config Edits ({_edits_said(found)})" if found else "Config Edits"
    release = here.title.removeprefix(f"{UPGRADE_TO}Platform ")
    answer = session.screen.menu(
        "What do you want to prepare?",
        [
            ("1", f"Upgrade Platform ({release}, local)"),
            ("2", f"{edits}, dropping the upgrade"),
            CANCEL,
        ],
    )
    return {"1": "upgrade", "2": "edits"}.get(answer)


# The local change -----------------------------------------------------------------


def _counting(
    session: Session,
    found: prepared.Prepared | None,
    commits: dict[str, str],
    copies: dict[str, Path],
    recorded: dict[str, SourceRecord],
) -> prepared.Prepared | None:
    """The local change while it is one: an upgrade until `main` is on its target or past it, and a
    Configuration Change while a repository's branch holds a commit `main` on GitHub doesn't, or
    its prepare copy no longer holds the one recorded."""
    if found is None:
        return None
    if found.kind == "upgrade":
        return None if _reached(session, found, recorded, commits, copies) else found
    lost = any(key in copies for key in prepared.missing(session.instance, found))
    return found if lost or prepared.ahead(session.instance, found, copies, commits) else None


def _reached(
    session: Session,
    found: prepared.Prepared,
    recorded: dict[str, SourceRecord],
    commits: dict[str, str],
    copies: dict[str, Path],
) -> bool:
    """Whether `main` is on the local upgrade's target, or on another release since it was
    prepared, which leaves it behind."""
    try:
        manifest = _local_manifest(session, found)
    except Stop:
        return False
    if targets.matches({"sources": manifest.sources}, recorded):
        return True
    for key, commit in prepared.brought(session.instance, found, copies).items():
        base = gitops.git("merge-base", commits[key], commit, cwd=copies[key]).stdout.strip()
        if SourceRecord.read(copies[key], base) != recorded[key]:
            return True
    return False


def _local_manifest(session: Session, found: prepared.Prepared) -> Manifest:
    """The manifest of the local upgrade's target."""
    if found.manifest:
        return parse(found.manifest, found.candidate or prepared.FILE)
    return session.releases.manifest(found.target or "")


def _same(found: prepared.Prepared | None, change: _Change) -> TypeGuard[prepared.Prepared]:
    """Whether the local change is this change: its kind, its target and, for an upgrade
    to a candidate, the Candidate Manifest."""
    if found is None or (found.kind, found.target) != (change.kind, change.target):
        return False
    manifest = change.manifest.text if change.channel == "canary" else None
    return change.kind != "upgrade" or found.manifest == manifest


def _copies(session: Session, manifest: Manifest) -> dict[str, Path]:
    """Each repository's prepare copy, in the manifest's order."""
    instance = session.instance
    return {
        item.key: places.clone(instance, places.PREPARE, instance.components[item.key])
        for item in manifest.order
        if item.key in instance.components
    }


def _stopped(run: Record, stop: Stop) -> Stop:
    """The stop a prepare ended with, naming its run, which the session records."""
    return Stop(stop.status, stop.message, **{**stop.detail, "run": run.id})


def _opened(
    session: Session, run: Record, doing: str, manifest: Manifest, standing: _Standing
) -> None:
    """Show a prepare's run as it starts, on screen and as an event."""
    session.screen.header(works_on=running.works_on(doing, targets.title(manifest), standing.runs))
    session.screen.section(running.MERGED, standing.merged.lines())
    session.screen.run_record(session.relative(run.folder) + "/")
    session.screen.emit(
        {"event": "run", "run": run.id, "kind": "prepare", "goal": run.data["goal"]}
    )


# What a prepare reads, and the change it takes -----------------------------------------------


def _standing(session: Session) -> _Standing:
    """The open change, the local change and the Platform Version the instance runs."""
    instance, releases = session.instance, session.releases
    found, states = settled(session, *open_change(session))
    if partly_merged(found, states):
        raise refuse_partly_merged(found, states, "preparing another change")
    open_now = found is not None and "open" in states.values()
    commits, copies = places.mains(instance)
    written = prepared.read(instance)
    recorded = places.records(copies)
    given = tuple(session.candidates())
    if written is not None and written.manifest:
        given = (parse(written.manifest, written.candidate or prepared.FILE), *given)
    try:
        current = targets.standing(instance, releases, recorded, given=given)
    except Stop:
        current = None
    here = _counting(session, written, commits, copies, recorded)
    manifest = running.reader(instance, releases, recorded, given)
    outputs = (
        applied.attempt(instance, manifest, copies) if manifest is not None else applied.Outputs()
    )
    runs = running.said(instance, releases, manifest, outputs, copies, given)
    unapplied = running.merged(instance, manifest, outputs, copies, commits)
    return _Standing(
        found=found,
        states=states,
        open_now=open_now,
        commits=commits,
        copies=copies,
        written=written,
        here=here,
        recorded=recorded,
        given=given,
        current=current,
        outputs=outputs,
        runs=runs,
        merged=unapplied,
    )


def _upgrade_change(target: Manifest, channel: str, command: str) -> _Change:
    """An upgrade to the target Platform Version."""
    # `_checked_upgrade` sets the goal and start, once its checks know where the upgrade starts.
    return _Change(
        kind="upgrade",
        target=target.platform_version,
        # The pull requests' title too, which their squash merge keeps.
        title=f"{UPGRADE_TO}{targets.title(target)}",
        manifest=target,
        change=target.change,
        channel=channel,
        goal="",
        command=command,
        said="Preparing the upgrade",
    )


def _open_change(session: Session, standing: _Standing, found: dict) -> _Change:
    """The instance's open change, which your commits are added to."""
    # Adding edits keeps the open change's kind and target. An upgrade keeps its target, and its
    # upgrade of each repository finds the branch already there.
    releases = session.releases
    change, title = found["change"], found["title"]
    kind, change_target = found.get("kind") or "configuration", found.get("target")
    manifest = upgrade_manifest(session, found)
    if manifest is None and kind == "upgrade":
        raise Stop(
            "failed",
            f"The instance's open change, {title}, was prepared from a candidate manifest this "
            "workstation can't read, so its edits can't be added here; nothing has changed.",
            reason="open-change",
        )
    manifest = manifest or targets.manifest_of(
        session.instance, releases, standing.recorded, given=standing.given
    )
    return _Change(
        kind=kind,
        target=change_target,
        title=title,
        manifest=manifest,
        change=change,
        channel=found.get("channel") or "stable",
        goal=f"prepare: your edits added to {title}",
        command="dp-instance prepare",
        said=f"Adding your edits to the {OPEN} change",
    )


def _configuration_change(session: Session, standing: _Standing) -> _Change:
    """A Configuration Change of the release `main` records."""
    manifest = targets.manifest_of(
        session.instance, session.releases, standing.recorded, given=standing.given
    )
    return _Change(
        kind="configuration",
        target=None,
        title=CONFIGURATION,
        manifest=manifest,
        change=CHANGE,
        channel="stable" if published(manifest.origin) else "canary",
        goal=f"prepare: a Configuration Change of Platform {manifest.platform_version}",
        command="dp-instance prepare",
        said="Preparing the configuration change",
    )


def _checked_upgrade(session: Session, standing: _Standing, change: _Change) -> _Change:
    """The upgrade, with where it starts, once its checks pass, in order."""
    instance, releases = session.instance, session.releases
    _check_mains(standing)
    # A candidate `main` is on already names it here, when nothing else does.
    given = (*standing.given, change.manifest)
    records = targets.manifest_of(instance, releases, standing.recorded, given=given)
    _check_applied(session, records, change.manifest, standing)
    start = targets.standing(instance, releases, standing.recorded, given=given, verified=True)
    targets.check_next_stop(start, releases, change.manifest)
    _check_adoption(session, records, standing)
    starts_at = targets.named(start.release) if start.release is not None else None
    return replace(
        change,
        goal=f"prepare: {starts_at or 'an unknown release'} → {targets.title(change.manifest)}",
        start=start.version or start.candidate,
        starts_at=starts_at,
    )


def _new_run(
    session: Session,
    standing: _Standing,
    change: _Change,
    manifest_file: str | None,
    *,
    flag: str,
    starts_upgrade: bool,
) -> Record:
    """A prepare's run, recorded as it starts."""
    run = Record.new(
        record.runs_folder(session.instance.state),
        "prepare",
        change.manifest.platform_version if change.kind == "upgrade" else None,
        change.goal,
        channel=change.channel,
        change=change.change,
        branch=gitops.run_branch(change.change),
        title=change.title,
        start=change.start,
        starts_at=change.starts_at,
        command=change.command,
        manifest_origin=manifest_file or change.manifest.origin,
        change_kind=change.kind,
        change_target=change.target,
        starts_upgrade=starts_upgrade,
        started_by={**session.operator, "at": now()},
    )
    run.manifest_path.write_text(change.manifest.text, encoding="utf-8")
    run.by = session.operator["who"]
    session.name(run)
    doing = f"{change.said} and opening pull requests" if flag == AND_OPEN else change.said
    _opened(session, run, doing, change.manifest, standing)
    return run


def _beside(session: Session, found: dict) -> None:
    """Say that the instance's open change is beside this one, and what this one holds of it."""
    by, mine = author(session.instance.root, found)
    said = (
        f"This change also holds its commits. Add to it with dp-instance prepare {UPDATE_OPEN}."
        if mine
        else "This change doesn't include it, and can't open until it's applied or closed."
    )
    session.screen.blank()
    session.screen.note(f"Open now, by {by}: {found['title']}\n{said}")


def _no_open_change() -> Stop:
    return Stop(
        "failed",
        "The instance has no recorded open change to add to. `dp-instance prepare --and-open` "
        "opens one; nothing has changed.",
        reason="no-open-change",
    )


def _adds_to(standing: _Standing, change: _Change) -> bool:
    """Whether the recorded change is open to add to: one of its pull requests is open, or it is
    an upgrade `main` isn't on the target of yet, whose missing parts anyone can open from that
    target. A Configuration Change's missing part is someone's commits, which stay in their local
    change."""
    if standing.open_now:
        return True
    return change.kind == "upgrade" and not targets.matches(
        {"sources": change.manifest.sources}, standing.recorded
    )


# The command -------------------------------------------------------------------------------


def prepare(
    session: Session,
    version: str | None,
    manifest_file: str | None,
    *,
    opening: bool = False,
    updating: bool = False,
) -> Result:
    screen = session.screen
    screen.reading("Reading the instance's repositories")
    # The upgrade's target is read first, so one this dp-instance can't read stops before
    # anything is fetched.
    named = version is not None or manifest_file is not None
    aimed = targets.target(session.releases, version, manifest_file) if named else None
    instance, releases = session.instance, session.releases
    flag = UPDATE_OPEN if updating else AND_OPEN if opening else ""
    if flag:
        github.check_signed_in(
            instance.root, [mapped.remote for mapped in instance.components.values()]
        )
    standing = _standing(session)
    here = standing.here
    screen.header(session.instance.key, standing.runs)
    if updating and standing.found is None:
        raise _no_open_change()
    asks = not named and session.interactive and not updating
    drops = False
    if asks and here is None:
        going, version = _ask_intent(session, standing.current, standing.commits)
        if not going:
            return Result("prepare", NO_CHANGES, "Nothing prepared.")
        aimed = targets.target(releases, version, None) if version is not None else None
    elif asks and here is not None and here.kind == "upgrade" and not opening:
        answer = _ask_local(session, here, standing.commits)
        if answer is None:
            return Result("prepare", NO_CHANGES, "Nothing prepared.")
        drops = answer == "edits"
    if aimed is not None:
        option = (
            f"--candidate {manifest_file}" if manifest_file else f"--to {aimed[0].platform_version}"
        )
        command = f"dp-instance prepare {option}"
        change = _checked_upgrade(session, standing, _upgrade_change(*aimed, command))
    elif updating and standing.found is not None:
        change = _open_change(session, standing, standing.found)
    elif here is not None and here.kind == "upgrade" and not drops:
        target, channel = _local_manifest(session, here), "canary" if here.manifest else "stable"
        local = _upgrade_change(target, channel, "dp-instance prepare")
        change = _checked_upgrade(session, standing, local)
    else:
        change = _configuration_change(session, standing)
    if updating and not _adds_to(standing, change):
        raise _no_open_change()
    change = replace(change, command=f"{change.command} {flag}".rstrip())
    # This dp-instance never runs an older release's code, so on an older release only an
    # upgrade is prepared.
    targets.refuse_older(change.manifest, releases)
    targets.refuse_below(change.manifest)
    listed_release(change.manifest, standing.copies)
    _check_under_way(session, change)
    same = _same(here, change)
    # An upgrade's first build takes no edits, because its migrate units must run first.
    starts = aimed is not None and not same
    run = _new_run(
        session,
        standing,
        change,
        manifest_file,
        flag=flag,
        starts_upgrade=starts,
    )
    try:
        if not flag and standing.found is not None and standing.open_now:
            _beside(session, standing.found)
        places.tidy(instance, screen.note)
        copies = _copies(session, change.manifest)
        building = Preparing(
            session,
            run,
            change.manifest,
            copies,
            standing.written,
            standing.read(),
            flag=flag,
        )
        building.build()
        if updating:
            # Adding to the open change ends only the local change of that change, once it opens.
            return building.end(None, same)
        replacing = here if not same else None
        # With nothing ahead of `main`, a rebuild, a dropped upgrade or a record that no longer
        # counts leaves no local change; a different local change stays.
        discards = standing.written is not None and (here is None or same or drops)
        return building.end(replacing, discards)
    except Stop as stop:
        raise _stopped(run, stop) from None
