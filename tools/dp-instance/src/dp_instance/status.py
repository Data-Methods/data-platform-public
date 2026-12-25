"""`dp-instance` alone, or `status`: where the instance stands, planning nothing.

It says what the platform runs, who holds the run lock, what there is to merge and release, then
what there is to apply, each template source `main` runs, the releases to move to, the last run when
it didn't complete, then each repository with its template's version and its components.
It reads each repository's `main` from GitHub into copies of its own, never your checkouts, so it
takes no run lock and reads beside any other command. The only commands it starts are the GitHub
CLI's reads, the Azure CLI's token and read-only component commands: the first repository's
`outputs aggregate` and each component's `repo adoption`. It reads no declaration. It asks
nothing, and waits for no run lock.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from pathlib import Path

from rich.text import Text

from . import (
    active,
    adoption,
    applied,
    branches,
    gitops,
    installed,
    listing,
    lock,
    places,
    record,
    running,
    sources,
    targets,
)
from .active import Held
from .instance import COMPONENTS, INFRASTRUCTURE, listed_components
from .manifest import candidate_number, dp_instance_entry, family, version_key
from .one_component import said
from .outcome import NO_CHANGES, UNREAD, Result, Stop
from .screen import GAP, Screen, grouped, link
from .session import Session
from .shared import CONTAINER
from .walk.plan_pass import step_name

# The commands that hold the run lock under a run they name, whose run status can tell under way
# from ended by the lock.
LOCKING = ("apply",)
# What status says of a run its record says runs, by whether it is under way: true, false, or
# None when that can't be known.
RUNNING = {
    True: "Under way.",
    False: (
        "Ended without finishing: its command doesn't hold the run lock. No run is carried on; "
        "`{command}` starts a new one."
    ),
    None: "Under way, or ended without its record saying how.",
}
# The two lists of what is left to do, in the order a person does them, and what status says when
# both are read and empty.
TO_MERGE = "To merge and release:"
TO_APPLY = "To apply, with dp-instance apply:"
NO_CHANGE = "Nothing to apply, merge or release."
# What status says of the list to apply when the shared state, which records the components behind
# an output, can't be read.
BEHIND_UNREAD = (
    "not all known: the shared state, which says what reads an output that changed, wasn't read."
)
# What follows a Template Repository Key in its Release Repository's name.
TEMPLATE = "-template"


def _versions(session: Session, detail: dict, held: dict[str, Held]) -> None:
    """Record where the records say the instance stands, each record, the release to upgrade to,
    the releases published after it, and which of them this dp-instance can't read.

    On a candidate not yet published, the newest release of its Platform Version is named as the
    upgrade.
    """
    releases = session.releases
    standing = active.standing(held.values(), releases)
    detail["standing"] = asdict(standing)
    detail["templates"] = {
        key: {
            "repo": item.repo,
            "commit": item.commit,
            "version": item.version,
            "platform_version": item.platform_version,
        }
        for key, item in held.items()
    }
    detail["current"] = targets.named(standing) if standing.at is not None else None
    if standing.at is None or standing.going is not None:
        detail["platform_version"], detail["upgrade_available"] = None, None
        detail["unread"], detail["releases"] = [], []
    if standing.at is None:
        raise targets.unnamed(held)
    if standing.going is not None:
        # An upgrade merged in part: the header names both, and no other release is offered.
        return
    if all(item.version is None for item in held.values()):
        # Every template at a source follows its Development Repository, not a release.
        detail["current"] = running.SOURCES
        detail["platform_version"], detail["upgrade_available"] = None, None
        detail["unread"], detail["releases"] = [], []
        return
    version = standing.published_as or standing.at
    stable = candidate_number(version) is None
    detail["platform_version"] = version if stable else None
    if stable:
        release = targets.next_release(releases, version)
    else:
        release = releases.latest_of(family(version))
    detail["upgrade_available"] = release
    reads = {
        item: releases.unread(item) is None
        for item in releases.published()
        if item in (detail["platform_version"], release) or version_key(item) > version_key(version)
    }
    detail["unread"] = [item for item, read in reads.items() if not read]
    detail["releases"] = [
        {"version": item, "reads": read}
        for item, read in reads.items()
        if version_key(item) > version_key(version)
    ]


def _own_version(session: Session, detail: dict) -> None:
    """This dp-instance's version, the newest published, and the one the published release `main`
    is on names, which `self update --to` installs."""
    releases = session.releases
    try:
        newest = next(reversed(releases.tools()), None)
    except Stop:
        newest = None
    version = detail.get("platform_version")
    tool = None
    if version is not None:
        try:
            tool = dp_instance_entry(releases.text(version), version)
        except Stop:
            tool = None
    detail["dp_instance"] = {
        "installed": installed.version(),
        "newest": newest,
        "offered": tool.version if tool is not None else None,
        "platform_version": version,
    }


def _runs(
    session: Session,
    detail: dict,
    copies: dict[str, Path],
    commits: dict[str, str],
) -> applied.Outputs:
    """Record what the platform runs, as the header says it, what is merged and not applied and
    what an apply left; the Component Outputs, read once."""
    instance, releases = session.instance, session.releases
    outputs = applied.attempt(instance, copies) if copies else applied.Outputs()
    detail["platform"] = running.said(instance, releases, outputs, copies)
    detail["merged"] = running.merged(instance, outputs, copies, commits)
    detail["left_to_apply"] = running.left(instance, outputs, detail["merged"], copies, commits)
    detail["undeployed"] = running.undeployed(outputs, detail["merged"], copies)
    try:
        detail["holders"] = {
            component.key: repository.key
            for repository in listing.of(copies)
            for component in repository.components
        }
    except Stop:
        detail["holders"] = {}
    return outputs


def _branches(session: Session, detail: dict, copies: dict[str, Path]) -> None:
    """Record each open pull request of dp-instance's branches, once `main` is read."""
    detail["branches"] = []
    try:
        detail["branches"] = [
            {"branch": item["branch"], "repository": key, "url": item["url"], "by": item["author"]}
            for key, copy in copies.items()
            for item in branches.open_dp_instance(copy, session.instance.components[key].remote)
        ]
    except Stop as stop:
        detail["branches_unread"] = stop.message


def _sources(
    session: Session, detail: dict, held: dict[str, Held], copies: dict[str, Path]
) -> None:
    """Record each template at a source on `main`: the ref it was taken from, who merged it, and
    its Development Repository's `main`, as GitHub says it."""
    detail["sources"] = []
    if all(item.version is not None for item in held.values()):
        return
    try:
        urls = {key: session.instance.components[key].remote for key in copies}
        listed = sources.on_main(session, held, copies, urls)
        detail["sources"] = sources.status_lines(listed, copies)
    except Stop as stop:
        detail["sources_unread"] = stop.message


def _behind(session: Session, detail: dict) -> None:
    """Each component an apply of one component left behind an output that changed, as the
    shared state records it, read whoever holds the run lock; none before there is a shared
    state, or when it can't be read, which its line says."""
    detail["behind"] = {}
    if detail["shared_state"] is not None:
        return
    try:
        detail["behind"] = session.located().behind()
    except Stop as stop:
        detail["shared_state"], detail["behind_read"] = f"not read: {stop.message}", False


def _adoption(
    session: Session, detail: dict, copies: dict[str, Path], aggregate: dict | None
) -> None:
    """Each Managed Repository's Adoption PR still to merge or release, read now from its
    component. The Completion Check passes only once each is merged and released.

    Only a component the Component Outputs record is asked, when they are read: one not deployed
    yet has no Adoption PR."""
    detail["adoption_read"], detail["adoption_prs"] = "now", []
    deployed = applied.registered(aggregate) if aggregate is not None else None
    try:
        if copies:
            detail["adoption_prs"] = adoption.outstanding(
                adoption.read(session.instance, copies, deployed)
            )
    except Stop as stop:
        detail["adoption_read"], detail["adoption_unread"] = "failed", stop.message


def _listed_differences(session: Session, detail: dict, copies: dict[str, Path]) -> None:
    """How the components Infrastructure lists differ from the repositories this instance maps.

    It reads the file `dp-infrastructure components` prints from, in `main`'s copy, so status
    starts no command for it.
    """
    copy = copies.get(INFRASTRUCTURE)
    path = copy / COMPONENTS if copy is not None else None
    if path is None or not path.is_file():
        return
    try:
        members = json.loads(path.read_text(encoding="utf-8"))["components"]
        listed = {member["template"]: key for key, member in members.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        detail["component_differences"] = None
        return
    mapped = {*session.instance.components} - {INFRASTRUCTURE}
    detail["component_differences"] = [
        *(
            f"{listed[template]}: listed in {COMPONENTS}, and no repository here is mapped to {template}"
            for template in sorted(listed.keys() - mapped - {INFRASTRUCTURE})
        ),
        *(
            f"{template}: mapped here, and not listed in {COMPONENTS}"
            for template in sorted(mapped - listed.keys())
        ),
    ]


def _pending(
    session: Session,
    detail: dict,
    aggregate: dict | None,
    unread: str | None,
    commits: dict[str, str],
) -> None:
    """Record each component whose `main` on GitHub is ahead of what it last applied, so `apply` is
    pending for it, and the check this workstation's last apply stopped at and those it went past,
    if any.

    Comparing with what the platform applied, not with a run, also counts a change applied
    outside a run.
    """
    detail["pending"], detail["stopped_at"], detail["went_past"] = None, None, []
    if aggregate is None:
        if unread is not None:
            detail["pending_unread"] = unread
        return
    detail["pending"] = applied.pending(
        session.instance, aggregate, applied.applied_commits(aggregate)[0], commits
    )
    last = next(iter(record.records(session.instance.state, ("apply",))), None)
    if last is not None:
        result = last.data.get("result") or {}
        detail["stopped_at"] = result.get("stopped_at")
        detail["went_past"] = result.get("went_past") or []
        # Each step's place in the apply's walk; a record written without one names no place.
        detail["places"] = {
            entry: item.get("place") or 0 for entry, item in (last.data.get("steps") or {}).items()
        }


def _shared(session: Session, detail: dict) -> lock.Holder | None:
    """Who holds the run lock. Before the state account exists, or without the shared state's
    container, nothing does."""
    detail["shared_state"], detail["behind_read"] = None, True
    try:
        found = session.located()
        try:
            there = found.ready()
        except Stop as stop:
            if stop.detail.get("reason") != "unanswered" or found.account_exists():
                raise
            detail["shared_state"] = "none yet: the state account doesn't exist yet"
            return None
        if not there:
            detail["shared_state"] = (
                f"missing: container {CONTAINER} in storage account {found.location.account} "
                "doesn't exist"
            )
            detail["behind_read"] = False
            return None
        held = lock.held(found)
    except Stop as stop:
        detail["shared_state"], detail["behind_read"] = f"not read: {stop.message}", False
        return None
    holder = held[0] if held is not None else None
    detail["lock"] = asdict(holder) if holder is not None else None
    detail["lock_held"] = held is not None
    return holder


def _last_run(session: Session, detail: dict, holder: lock.Holder | None) -> record.Record | None:
    """This workstation's last run of any kind, how it ended, and, for one whose record says it
    runs, whether its command still holds the run lock; its record, which names its command.

    It is the run whose record was written last, since two runs started in the same second may
    sort either way by name.
    """
    found = max(
        record.records(session.instance.state, None),
        key=lambda run: (run.folder / "run.json").stat().st_mtime_ns,
        default=None,
    )
    if found is None:
        detail["last_run"] = None
        return None
    said = (found.data.get("stop") or {}).get("message") or (found.data.get("result") or {}).get(
        "message"
    )
    detail["last_run"] = {
        "run": found.id,
        "kind": found.kind,
        "goal": found.data.get("goal"),
        "status": found.status,
        "message": said,
        "under_way": _under_way(found, detail, holder),
    }
    return found


def _under_way(found: record.Record, detail: dict, holder: lock.Holder | None) -> bool | None:
    """Whether a run its record says runs is under way: a run of a command that holds the run lock
    is while the lock names it, and ended once it doesn't. None when that can't be known: a run of
    another command, a lock not read, or one just taken by a command that hasn't named its run."""
    if found.status != "running" or found.kind not in LOCKING or "lock_held" not in detail:
        return None
    if not detail["lock_held"]:
        return False
    if holder is None or holder.run is None:
        return None
    return holder.run == found.id


def _component_states(aggregate: dict | None) -> dict[str, str]:
    """Each registered component: `active` once it has an applied commit, `pending` until then."""
    if aggregate is None:
        return {}
    commits = applied.applied_commits(aggregate)[0]
    states = {}
    for item in aggregate.get("components", []):
        key = (
            ((item.get("registration") or {}).get("component") or {})
            if isinstance(item, dict)
            else {}
        ).get("key")
        if isinstance(key, str):
            states[key] = "active" if commits.get(key) else "pending"
    return states


def _repositories(
    session: Session,
    detail: dict,
    held: dict[str, Held],
    copies: dict[str, Path],
    aggregate: dict | None,
) -> None:
    """Each Component Repository's template, Template Version or commit, and its components, with
    their states when the Component Outputs were read. A component neither registered nor listed
    in `components.json` isn't the instance's, so it is left out; with outputs not read, each listed
    one is shown.
    """
    states = _component_states(aggregate)
    try:
        kept = listed_components(copies) | states.keys()
    except Stop:
        # Without a list that can be read, every component is shown.
        kept = None
    try:
        members = {item.key: item.components for item in listing.of(copies)}
    except Stop:
        members = {}
    repositories = []
    for item in session.instance.repositories:
        found: dict = {"repository": item.name, "name": gitops.parse_repository_url(item.remote)[1]}
        template = item.template
        source = held.get(template)
        if source is not None:
            found["template"] = source.repo.rsplit("/", 1)[-1]
            found.update(
                {"template_version": source.version}
                if source.version
                else {"template_commit": source.commit[:12]}
            )
        components = {
            member.key: states.get(member.key, "not registered") if aggregate is not None else None
            for member in members.get(template, ())
            if kept is None or member.key in kept
        }
        if components:
            found["components"] = components
        repositories.append(found)
    detail["repositories"] = repositories


def _instance(session: Session, detail: dict, run: str) -> None:
    """Read the versions, the repositories and the branches under way from `main` on GitHub,
    in copies of this run's own, and what the platform runs."""
    commits: dict[str, str] = {}
    copies: dict[str, Path] = {}
    held: dict[str, Held] = {}
    try:
        commits, copies = session.mains(places.SOURCE, run)
        held = active.on_main(copies)
        _versions(session, detail, held)
    except Stop as stop:
        # A release this dp-instance can't read is shown by the stop, which names the one that can.
        known = stop.detail.get("reason") == UNREAD
        said = stop.message if known else f"unknown: {stop.message}"
        detail["release_unknown"] = said
    _own_version(session, detail)
    outputs = _runs(session, detail, copies, commits)
    aggregate, why = outputs.found, outputs.stop.message if outputs.stop is not None else None
    _repositories(session, detail, held, copies, aggregate)
    _listed_differences(session, detail, copies)
    _branches(session, detail, copies)
    _sources(session, detail, held, copies)
    _pending(session, detail, aggregate, why, commits)
    _behind(session, detail)
    _adoption(session, detail, copies, aggregate)


# The screen prints only facts its JSON result carries, and of those only what isn't ordinary.


def _show_held(screen: Screen, detail: dict) -> None:
    """The shared state when it isn't read, and who holds the run lock."""
    if detail["shared_state"]:
        screen.labelled("Shared state:", detail["shared_state"])
    if detail.get("lock_held"):
        holder = lock.Holder(**detail["lock"]) if detail["lock"] else None
        said = holder.describe() if holder else "just taken by a command that hasn't named itself"
        lines = [Text(said)]
        if holder is not None and holder.run:
            # Only the command that holds it releases it, as it ends.
            clears = f"`dp-instance unlock {holder.run}` clears it"
            lines.append(Text(f"If it hangs while its process is alive, {clears}."))
        screen.section("Run lock:", lines)


def _to_merge(detail: dict) -> list[Text]:
    """Each open pull request of dp-instance's to merge, and each Adoption PR to merge or
    release."""
    lines = [
        Text.assemble(
            f"- Merge {item['branch']}, by {item['by']}: ", link(item["url"], item["url"])
        )
        for item in detail["branches"]
    ]
    lines += [
        Text.assemble(
            f"- {adoption.left(item).capitalize()} the Adoption PR: ",
            link(item["url"], item["url"]),
        )
        for item in detail["adoption_prs"]
    ]
    if adoption.may_hold_runs(detail["adoption_prs"]):
        lines.append(Text(adoption.RELEASE_SOON))
    return lines


def _to_apply(detail: dict) -> list[Text]:
    """What an apply would bring to the platform, by repository: each commit merged and not
    applied, the components an apply left, those not deployed, and each that reads an output
    that changed since."""
    rows: dict[str, list[str]] = {}
    for item in detail["merged"].commits:
        rows.setdefault(item["repository"], []).append(item["subject"])
    for item in detail["merged"].unknown:
        rows.setdefault(item["repository"], []).append(item["message"])
    holders = detail["holders"]
    left: dict[str, list[str]] = {}
    for key in detail["left_to_apply"]:
        left.setdefault(holders.get(key, key), []).append(key)
    others = {holders.get(key, key) for key in (*detail["undeployed"], *detail["behind"])}
    for repository, keys in left.items():
        # The repository's commits are applied to its other components, and none of those is to
        # apply for another reason.
        only = "only " if repository in rows and repository not in others else ""
        are = "is" if len(keys) == 1 else "are"
        rows.setdefault(repository, []).append(f"{only}{said(keys)} {are} left to apply")
    undeployed: dict[str, list[str]] = {}
    for key in detail["undeployed"]:
        undeployed.setdefault(holders.get(key, key), []).append(key)
    for repository, keys in undeployed.items():
        arent = "isn't" if len(keys) == 1 else "aren't"
        rows.setdefault(repository, []).append(f"{said(keys)} {arent} deployed")
    for key, names in detail["behind"].items():
        # An apply that couldn't compare its outputs names its component alone.
        changed = [name for name in names if "/" in name]
        unsure = [name for name in names if "/" not in name]
        for read, how in ((changed, "changed"), (unsure, "may have changed")):
            if read:
                row = f"{key} reads {said(read)}, which {how}"
                rows.setdefault(holders.get(key, key), []).append(row)
    return grouped((repository, fact) for repository, facts in rows.items() for fact in facts)


def _show_left(screen: Screen, detail: dict) -> None:
    """What there is to merge and release, then what there is to apply, or that there is
    neither; and where this workstation's last apply stopped and went past while a component is
    pending."""
    merging, applying = _to_merge(detail), _to_apply(detail)
    unread, unsaid = detail.get("branches_unread"), detail.get("adoption_unread")
    screen.blank()
    if unread:
        screen.labelled(TO_MERGE, f"not read: {unread}")
    if unsaid:
        screen.labelled("Adoption PR:", f"not read now: {unsaid}")
        # Whether the platform is deployed is known only once the Component Outputs are read.
        if detail["pending"] is not None:
            screen.note(adoption.RELEASE_SOON)
    screen.section(TO_MERGE, merging)
    if detail.get("pending_unread"):
        screen.blank()
        screen.labelled("To apply:", f"not checked: {detail['pending_unread']}")
    elif not detail["behind_read"]:
        screen.blank()
        screen.labelled("To apply:", BEHIND_UNREAD)
    screen.section(TO_APPLY, applying)
    # Known only once the Component Outputs and the shared state are read.
    known = detail["pending"] is not None and detail["behind_read"]
    if known and not (merging or applying or unread or unsaid):
        screen.note(NO_CHANGE)
    if detail["pending"]:
        places = detail.get("places") or {}

        def named(step: str) -> str:
            return step_name(places.get(step, 0), step)

        if detail["stopped_at"]:
            screen.section("Last apply here stopped at:", [Text(named(detail["stopped_at"]))])
        past = [Text(f"- {named(step)}") for step in detail["went_past"]]
        screen.section("Last apply here went past:", past)


def _show_sources(screen: Screen, detail: dict) -> None:
    """Each template source `main` runs."""
    screen.blank()
    if detail.get("sources_unread"):
        screen.labelled("Sources:", f"not read: {detail['sources_unread']}")
    screen.section("Sources:", [Text(_source_said(item)) for item in detail["sources"]])


def _source_said(item: dict) -> str:
    """A source's line: `at main` with `main`'s commit when it holds exactly `main`'s files, else
    its commit, ref and who merged it, and `main`'s commit."""
    if item["at_main"]:
        return f"{item['template']} at main ({item['main_commit'][:7]})"
    ref = f", from {item['ref']}" if item["ref"] else ""
    return (
        f"{item['template']} at {item['commit'][:7]}{ref}, by {item['by']}; main is at "
        f"{item['main_commit'][:7]}"
    )


def _show_releases(screen: Screen, detail: dict) -> None:
    """The releases to move to, and this dp-instance beside the one the release names."""
    screen.blank()
    if detail.get("release_unknown"):
        screen.labelled("Release:", detail["release_unknown"])
    elif detail.get("current") and detail["current"] != detail["platform"]:
        # Where `main`'s records stand, when the platform runs something else.
        screen.labelled("On main:", detail["current"])
    upgrade = detail.get("upgrade_available")
    if upgrade:
        screen.labelled("Upgrade available:", upgrade)
    others = [
        Text(f"- {item['version']}")
        for item in detail.get("releases", ())
        if item["version"] != upgrade
    ]
    screen.section("Also published:", others)
    own = detail["dp_instance"]
    offered, installed_now = own["offered"], own["installed"]
    if offered and installed_now and not installed.at_least(installed_now, offered):
        screen.note(
            f"{detail['current']} names dp-instance {offered}; `dp-instance self update --to "
            f"{own['platform_version']}` installs it."
        )


def _show_last_run(screen: Screen, last: dict | None, run: record.Record | None) -> None:
    """This workstation's last run, and how it ended, unless it completed."""
    if last is None or run is None or last["status"] == "complete":
        return
    said, word = last["message"] or "", last["status"].capitalize()
    if last["status"] == "running":
        said = RUNNING[last["under_way"]].format(command=_starts_again(run))
    elif said and not said.startswith(word):
        said = f"{word}: {said}"
    screen.section("Last run:", [Text(last["run"]), Text(said or f"{word}.")])


def _starts_again(run: record.Record) -> str:
    """The command that starts a run like the last: a prepare's own, as its record names it, or
    `dp-instance plan` or `dp-instance apply`."""
    return run.data.get("command") or f"dp-instance {run.kind}"


def _template_said(item: dict) -> str:
    """A repository's Template Version or commit, with its template's name only when it isn't
    the repository's own, and `(dev)` for its own Development Repository."""
    said = item.get("template_version") or item.get("template_commit") or ""
    template, own = item.get("template"), f"{item['repository']}{TEMPLATE}"
    if template is None:
        return said
    if template == f"{own}{gitops.DEVELOPMENT_SUFFIX}":
        return f"{said} (dev)"
    return said if template == own else f"{said} (from {template})"


def _show_repositories(screen: Screen, detail: dict) -> None:
    """Each repository with its template's version or commit, and its components, each with its
    state when it isn't active."""
    lines: list[Text] = []
    for item in detail["repositories"]:
        if lines:
            lines.append(Text())
        lines.append(Text(f"{item['repository']}{GAP}{_template_said(item)}".rstrip()))
        for key, state in (item.get("components") or {}).items():
            lines.append(Text(f"- {key}" if state in (None, "active") else f"- {key} ({state})"))
    screen.section("Repositories and components:", lines)
    if "component_differences" in detail:
        differences = detail["component_differences"]
        if differences is None:
            screen.note(f"{COMPONENTS} can't be read.")
        screen.section(
            "Component differences:", [Text(f"- {difference}") for difference in differences or ()]
        )


def status(session: Session) -> Result:
    screen = session.screen
    instance = session.instance
    detail: dict = {"lock": None}
    screen.reading("Reading the run lock and this workstation's last run")
    holder = _shared(session, detail)
    last = _last_run(session, detail, holder)
    screen.reading("Reading the instance's repositories")
    # Read in copies of this status's own, which no other command uses, so it takes no run lock.
    run = f"status-{uuid.uuid4().hex[:12]}"
    try:
        _instance(session, detail, run)
    finally:
        places.remove_own(
            session.instance.own(places.SOURCE, f"{run}/{key}") for key in instance.components
        )
    own = detail["dp_instance"]["installed"] or "a local copy, not a published version"
    screen.header(instance.key, detail["platform"], f"dp-instance {own}")
    screen.blank()
    _show_held(screen, detail)
    _show_left(screen, detail)
    _show_sources(screen, detail)
    _show_releases(screen, detail)
    _show_last_run(screen, detail["last_run"], last)
    _show_repositories(screen, detail)
    screen.read()
    detail.update(detail.pop("merged").describe())
    for internal in ("left_to_apply", "holders", "undeployed", "behind_read"):
        del detail[internal]
    return Result("status", NO_CHANGES, None, detail)
