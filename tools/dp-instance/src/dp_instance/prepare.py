"""`dp-instance prepare`: build a change to the instance's template code, and open its pull
requests.

With `--to` it is a Platform Upgrade to a published Platform Version, or to a candidate's
manifest file, on `platform-<version>`; with `--source`, the manifest `main` is on with each named
template at its Development Repository's commit, on `platform-source/<template>`; `--to main` is
`--source <template>=main` for every mapped template. It builds in its
own copies, from `main` as GitHub holds it (`preparing`), and shows what changes. With
`--open-prs` it pushes each branch and opens one pull request per repository, or updates those
open. Nothing else changes: no step runs, nothing is planned and nothing changes in the cloud.

It takes no run lock: it writes only its own copies, its branches and their pull requests.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path

from . import (
    active,
    adoption,
    applied,
    github,
    gitops,
    installed,
    listing,
    manifest,
    places,
    record,
    sources,
    targets,
    template_sources,
)
from .active import Held
from .instance import SourceRecord, walked
from .manifest import Manifest
from .outcome import Result, Stop
from .preparing import (
    Opening,
    branch_refs,
    build,
    differing,
    not_pushed,
    nothing_to_prepare,
    opened_result,
    say_needs,
)
from .record import Record, now
from .screen import Screen, grouped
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


def _registered(session: Session, copies: dict[str, Path], why: str) -> set[str]:
    """Each component the Component Outputs record; one that can't be read stops, saying ``why``
    they are read."""
    try:
        return applied.registered(applied.attempt(session.instance, copies).taken())
    except Stop as stop:
        raise Stop(
            "failed",
            f"The Component Outputs couldn't be read now: {stop.message} {why}; nothing has changed.",
            reason="outputs-unread",
        ) from None


def _check_dropped(session: Session, target: Manifest, start: str, copies: dict[str, Path]) -> None:
    """Refuse an upgrade to a release that leaves out a mapped repository's template: while one
    of its components is deployed, until it is switched off and destroyed on the current release;
    then until its entries leave `components.json` and `setup` maps it no more."""
    dropped = sorted(key for key in copies if key not in target.templates)
    if not dropped:
        return
    deployed = _registered(session, copies, "An upgrade reads which components are deployed")
    release = f"Platform {target.platform_version}"
    for template in dropped:
        keys = [item.key for item in listing.read(template, copies[template]).components]
        running = [key for key in keys if key in deployed]
        if running:
            said = " and ".join(running)
            message = (
                f"{release} doesn't include {template}, whose {said} {'is' if len(running) == 1 else 'are'} "
                f"deployed. Set {'it' if len(running) == 1 else 'them'} `enabled: false` in "
                f"components.json and apply on Platform {start} first; once destroyed, delete "
                f"{'its entry' if len(running) == 1 else 'their entries'} and run `dp-instance "
                "setup`. Nothing has changed."
            )
        else:
            message = (
                f"{release} doesn't include {template}, which the map holds. Delete the entries of "
                f"{' and '.join(keys)} from components.json and run `dp-instance setup`. Nothing "
                "has changed."
            )
        raise Stop("failed", message, reason="dropped", template=template)


def _check_adoption(session: Session, copies: dict[str, Path]) -> None:
    """Refuse an upgrade to another release family until each Managed Repository's Adoption PR from
    the previous upgrade is released, or while one can't be read.

    Only a component the Component Outputs record is asked: one not deployed yet has no Managed
    Repository.
    """
    try:
        deployed = applied.registered(applied.attempt(session.instance, copies).taken())
        found = adoption.read(session.instance, copies, deployed)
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
        commit, held = target.templates[template].commit, recorded[template]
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


def _guard_sources(
    session: Session,
    target: Manifest,
    held: Mapping[str, Held],
    copies: Mapping[str, Path],
    named: Mapping[str, str] | None,
    built: Collection[str],
    *,
    open_prs: bool,
) -> None:
    """Ask before a target replaces a source another person merged, and refuse another person's
    open pull request of a source branch this names, each only in a repository the build
    changes; without ``open_prs``, notes only."""
    replaced = {
        key: item
        for key, item in held.items()
        if key in built and item.version is None and target.commit(key) not in (None, item.commit)
    }
    changing = [key for key in named or () if key in built]
    if not replaced and not changing:
        return
    urls = {key: session.instance.components[key].remote for key in copies}
    if changing:
        sources.refuse_open(
            session, {key: copies[key] for key in changing}, urls, refusing=open_prs
        )
    found = sources.on_main(session, replaced, copies, urls)
    if not named:
        put_back: str | None = targets.title(target)
    elif all(ref == targets.MAIN for ref in named.values()):
        put_back = targets.MAIN
    else:
        put_back = None
    sources.ask_replace(
        session,
        found,
        {key: entry.commit for key, entry in target.templates.items()},
        put_back=put_back,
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
    session.name(run)
    run.manifest_path.write_text(target.text, encoding="utf-8")
    run.by = session.operator["who"]
    session.screen.header(
        works_on=f"Preparing {targets.release(target)} from {on}{', with' if target.sources else ''}",
        listed=targets.sources(target),
    )
    session.screen.run_record(session.relative(run.folder) + "/")
    session.screen.emit({"event": "run", "run": run.id, "kind": "prepare", "goal": goal})
    return run


def _note_same_version(screen: Screen, target: Manifest) -> None:
    """Note an install at the version the target names, from another commit."""
    named, origin = target.dp_instance, installed.origin()
    if named is None or origin is None or installed.version() != named.version:
        return
    if origin[1] != named.commit:
        screen.note(
            f"This dp-instance {named.version} is installed from {origin[1][:7]}, and "
            f"{targets.release(target)} names {named.commit[:7]}.",
            "orange1",
        )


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
    if to == targets.MAIN:
        to, named = None, targets.at_main(instance.components)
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
    with places.own_set(instance, places.PREPARE) as kind:
        return _prepare(
            session, kind, aimed, named, command, option, open_prs=open_prs, auto_merge=auto_merge
        )


def _prepare(
    session: Session,
    kind: str,
    aimed: Manifest | None,
    named: Mapping[str, str] | None,
    command: str,
    option: str,
    *,
    open_prs: bool,
    auto_merge: bool,
) -> Result:
    """Build the target, or the one the sources make, in the set of copies ``kind`` names, and
    open its pull requests when asked."""
    screen, instance, releases = session.screen, session.instance, session.releases
    with screen.timed("Fetching each repository's main"):
        mains, copies = session.mains(kind)
    _check_mains(copies)
    gitops.check_identity(copies.values())
    held = active.on_main(copies)
    standing = active.standing(held.values(), releases)
    screen.header(instance.key)
    start = targets.start(standing, aimed, held)
    if named:
        on = active.manifest(held, start)
        aimed = template_sources.on_sources(instance, on, places.records(copies), named)
    assert aimed is not None
    target = aimed
    targets.check_next_stop(start, releases, target)
    _note_same_version(screen, target)
    walked(copies)
    if target.platform_version != start:
        _check_dropped(session, target, start, copies)
        # A release of the start's family changes no configuration, state or database revision, so
        # its apply carries it onto the open Adoption PR, and one release of that pull request
        # deploys both.
        if manifest.family(target.platform_version) != manifest.family(start):
            _check_adoption(session, copies)
    refs = branch_refs(named)
    goal = f"prepare: Platform {start} → {targets.title(target)}"
    run = _new_run(session, target, command, goal, f"Platform {start}")
    try:
        upgrading = target.platform_version != standing.at
        if not differing(
            target, held, copies, upgrading=upgrading, published_as=standing.published_as
        ):
            if open_prs:
                # Your own pull requests of the target's branches change nothing any more.
                opening = Opening(
                    build(session, run, target, copies, mains, held, standing, refs=refs),
                    {},
                    option,
                    named,
                )
                opening.close_stale(opening.open_branches())
            return nothing_to_prepare(session, run, target)
        recorded = places.records(copies)
        building = build(
            session, run, target, copies, mains, held, standing, refs=refs, start=start
        )
        built = building.built()
        # Asked and shown only for what the build changes: a source `main` holds needs no step.
        changing = {key: ref for key, ref in (named or {}).items() if key in built}
        _guard_sources(session, target, held, copies, named, built, open_prs=open_prs)
        _show_sources(session, recorded, target, changing)
        building.show(built)
        if not built:
            if open_prs:
                opening = Opening(building, {}, option, named)
                opening.close_stale(opening.open_branches())
            return nothing_to_prepare(session, run, target, held_files=True)
        if not open_prs:
            needs = building.needing(built)
            say_needs(building, needs, option, opened=False)
            return not_pushed(building, option, needs)
        opening = Opening(building, built, option, named)
        opened = opening.open()
        # Values a person committed on the branch are kept by the push, so they count.
        needs = building.needing(opening.built)
        merging = auto_merge and not needs
        say_needs(building, needs, option, opened=True, auto_merge=auto_merge and bool(needs))
        states = opening.auto_merge(opened) if merging else None
        return opened_result(building, opened, states, needs)
    except Stop as stop:
        raise Stop(stop.status, stop.message, **{**stop.detail, "run": run.id}) from None
