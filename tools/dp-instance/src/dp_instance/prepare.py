"""`dp-instance prepare`: build a change to the instance's template code, and open its pull
requests.

With `--to` it is a Platform Upgrade to a published Platform Version, or to a candidate's
manifest file, on `platform-<version>`; with `--source`, the manifest `main` is on with each named
template at its Development Repository's commit, on `platform-source/<template>`. It builds in its
own copies, from `main` as GitHub holds it (`preparing`), and shows what changes. With
`--open-prs` it pushes each branch and opens one pull request per repository, or updates those
open. Nothing else changes: no step runs, nothing is planned and nothing changes in the cloud.

It takes no run lock: it writes only its own copies, its branches and their pull requests.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from . import adoption, applied, github, places, record, runs, sources, targets, template_sources
from .instance import SourceRecord, listed_release
from .manifest import Manifest, family, version_key
from .outcome import Result, Stop
from .preparing import (
    Opening,
    build,
    carried,
    differing,
    not_pushed,
    nothing_to_prepare,
    opened_result,
)
from .record import Record, now
from .screen import grouped
from .session import Session


def _check_mains(copies: Mapping[str, Path]) -> None:
    """Refuse an upgrade while a mapped repository, such as a joining component's, has no `main`
    on GitHub to upgrade."""
    absent = [key for key, copy in copies.items() if not places.fetched_before(copy)]
    if not absent:
        return
    has, its = ("has", "its") if len(absent) == 1 else ("have", "their")
    raise Stop(
        "failed",
        f"{', '.join(absent)} {has} no main on GitHub yet, which an upgrade starts from. Apply "
        f"the config change that adds it first, or revert {its} entry, move {its} checkout "
        "out of the instance folder and run `dp-instance setup`. Nothing has changed.",
        reason="no-main",
        repositories=absent,
    )


def _check_adoption(session: Session, manifest: Manifest, copies: dict[str, Path]) -> None:
    """Refuse an upgrade to another Platform Version until each Managed Repository's Adoption PR from
    the previous upgrade is released, or while one can't be read.

    Only a component the Component Outputs record is asked: one not deployed yet has no Managed
    Repository.
    """
    try:
        deployed = (
            applied.registered(applied.attempt(session.instance, manifest, copies).taken())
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
        "changed; config changes go on meanwhile.",
        reason="adoption",
        adoption_prs=left,
    )


def _commits(count: int) -> str:
    return f"{count} commit{'' if count == 1 else 's'}"


def _show_sources(
    session: Session,
    recorded: Mapping[str, SourceRecord],
    target: Manifest,
    named: Mapping[str, str],
) -> None:
    """Show each source: its commit, the commit `main` records, which it replaces, and what
    GitHub's compare with the template's `main` says of each. A replaced commit that shares no
    history with `main` is a Template Release's or a candidate's build, the ordinary start, and
    gets no line. A compare that can't be read is said and stops nothing."""
    screen, root = session.screen, session.instance.root
    for template, ref in sorted(named.items()):
        commit, held = target.sources[template], recorded[template]
        said = commit if ref == commit else f"{commit}, {ref}"
        rows = [(template, said), (template, f"replaces {held.commit}")]
        screen.section("Source:", grouped(rows))
        try:
            _, behind = github.compare(root, held.development_url, "main", commit)
            if behind:
                screen.note(
                    f"{template}'s source is {_commits(behind)} behind main; rebase it.", "orange1"
                )
            status, _ = github.compare(root, held.development_url, "main", held.commit)
            if status in ("ahead", "diverged"):
                screen.note(f"It replaces {held.commit[:7]}, which isn't on main.", "orange1")
        except Stop as stop:
            why = (
                f"the GitHub CLI isn't signed in to {stop.host}"
                if isinstance(stop, github.SignedOut)
                else stop.message.rstrip(".")
            )
            screen.note(f"{template}'s compare with main couldn't be read: {why}.", "orange1")


def _remaining(target: Manifest, recorded: Mapping[str, SourceRecord]) -> str | None:
    """Where an upgrade merged in part starts, when ``target`` is the upgrade: the oldest
    Platform Version the records name. None when no record is at the target's commit."""
    if not any(target.sources.get(key) == item.commit for key, item in recorded.items()):
        return None
    if any(key not in target.sources for key in recorded):
        raise targets.part_merged(recorded)
    versions = [item.platform_version for item in recorded.values() if item.platform_version]
    if not versions:
        raise targets.part_merged(recorded)
    return min(versions, key=version_key)


def _guard_sources(
    session: Session,
    target: Manifest,
    recorded: Mapping[str, SourceRecord],
    copies: Mapping[str, Path],
    named: Mapping[str, str] | None,
    *,
    open_prs: bool,
) -> None:
    """Ask before a target replaces a source another person merged, and refuse another person's
    open pull request of a source branch this names; without ``open_prs``, notes only."""
    releases = session.releases
    replaced = {
        key: item
        for key, item in recorded.items()
        if target.sources.get(key) not in (None, item.commit)
        and not releases.released(key, item.commit)
    }
    if not replaced and not named:
        return
    urls = {key: session.instance.components[key].remote for key in copies}
    if named:
        sources.refuse_open(session, {key: copies[key] for key in named}, urls, refusing=open_prs)
    found = sources.on_main(session, releases, replaced, copies, urls)
    sources.ask_replace(
        session,
        found,
        target.sources,
        put_back=None if named else targets.title(target),
        asking=open_prs,
    )


def _new_run(session: Session, target: Manifest, command: str, goal: str, on: str) -> Record:
    """A prepare's run, recorded on this workstation as it starts."""
    run = Record.new(
        record.runs_folder(session.instance.state),
        "prepare",
        target.platform_version,
        goal,
        command=command,
        manifest_origin=target.origin,
        started_by={**session.operator, "at": now()},
    )
    run.manifest_path.write_text(target.text, encoding="utf-8")
    run.by = session.operator["who"]
    session.name(run)
    session.screen.header(works_on=f"Preparing {targets.title(target)}, from {on}")
    session.screen.run_record(session.relative(run.folder) + "/")
    session.screen.emit({"event": "run", "run": run.id, "kind": "prepare", "goal": goal})
    return run


# The command -------------------------------------------------------------------------------


def prepare(
    session: Session,
    to: str | None,
    named: Mapping[str, str] | None = None,
    *,
    open_prs: bool = False,
    auto_merge: bool = False,
) -> Result:
    screen, instance, releases = session.screen, session.instance, session.releases
    open_prs = open_prs or auto_merge
    if named:
        option = " ".join(f"--source {name}={ref}" for name, ref in named.items())
    else:
        option = f"--to {to}"
    command = f"dp-instance prepare {option}"
    screen.reading("Reading the instance's repositories")
    # A version's or a file's target is read first, so one this dp-instance can't read stops
    # before anything is fetched. Sources are taken on the manifest `main` is on, read below.
    with screen.timed("Checking the target and the GitHub sign-in"):
        aimed = None if named or to is None else targets.target(releases, to)
        signed_in = github.check_signed_in(
            instance.root, [mapped.remote for mapped in instance.components.values()]
        )
        session.logins.update(signed_in)
    dropped = runs.drop_earlier_prepared(instance)
    with screen.timed("Fetching each repository's main"):
        mains, copies = places.mains(instance, places.PREPARE)
    with screen.timed("Reading the change dp-instance 8.0.0 opened"):
        runs.refuse_earlier(runs.settle_earlier(session, copies, mains), command)
    _check_mains(copies)
    recorded = places.records(copies)
    resolved = targets.resolve(releases, recorded, session.stored)
    on = resolved.manifest if resolved is not None else None
    screen.header(instance.key)
    if dropped is not None:
        screen.blank()
        screen.note(dropped)
    if on is not None:
        start = on.platform_version
    elif aimed is not None and (remaining := _remaining(aimed[0], recorded)) is not None:
        start = remaining
    else:
        raise targets.part_merged(recorded)
    if named:
        assert on is not None
        aimed = template_sources.on_sources(instance, on, recorded, named)
    assert aimed is not None
    target, channel = aimed
    targets.check_next_stop(start, releases, target)
    if on is not None:
        target = carried(target, on, recorded, session)
    listed_release(target, copies)
    if target.platform_version != start and on is not None:
        _check_adoption(session, on, copies)
    goal = f"prepare: Platform {start} → {targets.title(target)}"
    run = _new_run(session, target, command, goal, f"Platform {start}")
    try:
        if not differing(target, recorded, copies):
            if open_prs:
                # Your own pull requests of the target's branches change nothing any more.
                opening = Opening(
                    build(session, run, target, channel, copies, mains, recorded), {}, option, named
                )
                opening.close_stale(opening.open_branches())
            return nothing_to_prepare(session, run, target)
        _guard_sources(session, target, recorded, copies, named, open_prs=open_prs)
        if named:
            _show_sources(session, recorded, target, named)
        building = build(session, run, target, channel, copies, mains, recorded, start=start)
        built = building.built()
        building.show(built)
        if not built:
            return nothing_to_prepare(session, run, target)
        if not open_prs:
            return not_pushed(building, option)
        if any(not releases.released(key, commit) for key, commit in target.sources.items()):
            # Stored before any push, so `main` is never on a manifest nothing names.
            through = resolved.through if resolved is not None else ()
            session.connect().add_manifest(
                targets.stored_as(releases, target),
                dict(named) if named else None,
                family(start),
                through,
            )
        opening = Opening(building, built, option, named)
        opened = opening.open()
        states = opening.auto_merge(opened) if auto_merge else None
        return opened_result(building, opened, states)
    except Stop as stop:
        raise Stop(stop.status, stop.message, **{**stop.detail, "run": run.id}) from None
