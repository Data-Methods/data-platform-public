"""`dp-instance` alone, or `status`: where the instance stands, planning nothing.

It states facts and suggests nothing: what the platform runs, what is under way, such as who holds
the run lock and dp-instance's open pull requests, what an apply left, the components an apply of
one component left behind, each template source `main` runs, what earlier dp-instance versions
left, the releases to move to, the last run when it didn't complete, then each repository with its
template's version and its components. It reads each repository's `main` from GitHub into
dp-instance's own copies, never your checkouts, holding the run lock briefly so no other command
uses them meanwhile; while another command holds the lock, it reads only the shared state, and
says what the platform ran as that command started. The only commands it starts are the GitHub
CLI's reads, the Azure CLI's token and read-only component commands: the first repository's
`outputs aggregate` and each component's `repo adoption`. It reads no declaration. It asks
nothing, and waits for no run lock.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from rich.text import Text

from . import (
    adoption,
    applied,
    branches,
    gitops,
    installed,
    lock,
    places,
    record,
    running,
    runs,
    sources,
    targets,
)
from .instance import COMPONENTS, INFRASTRUCTURE, listed_components, template_version
from .manifest import Manifest, dp_instance_entry, family, published, sourced, version_key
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
# What status says when no upgrade or pull request is open, and nothing is left to apply.
NO_CHANGE = "Nothing under way."
# What follows a Template Repository Key in its Release Repository's name.
TEMPLATE = "-template"
# What status says over each component an apply of one component left behind, with the outputs
# it reads that changed.
NOT_AT_MAIN = "Not at main, behind an output that changed:"
# What status says of the Adoption PRs left open.
LEFT_OPEN = (
    "No run waits for these.",
    "The Completion Check, dp-instance plan ending with no changes, passes once each is merged and "
    "released.",
)


def _versions(session: Session, detail: dict, recorded: dict) -> Manifest | None:
    """Record where the records say the instance stands, the release to upgrade to, the releases
    published after it, and which of them this dp-instance can't read; the manifest `main` is on.

    On a candidate, the newest release of its Platform Version is named as the upgrade.
    """
    releases = session.releases
    manifest = targets.on_main(releases, recorded, session.stored) if recorded else None
    version = manifest.platform_version if manifest is not None else None
    stable = manifest is not None and published(manifest.origin)
    detail["current"] = targets.title(manifest) if manifest is not None else None
    detail["platform_version"] = version if stable else None
    release = None
    if version is not None and stable:
        release = targets.next_release(releases, version)
    elif version is not None:
        detail["candidate_of"] = version
        detail["candidate"] = targets.candidate_number(manifest) if manifest else None
        release = releases.latest_of(family(version))
    detail["upgrade_available"] = release
    reads = {
        item: releases.unread(item) is None
        for item in releases.published()
        if item in (detail["platform_version"], release)
        or (version is not None and version_key(item) > version_key(version))
    }
    detail["unread"] = [item for item, read in reads.items() if not read]
    detail["releases"] = [
        {"version": item, "reads": read}
        for item, read in reads.items()
        if version is not None and version_key(item) > version_key(version)
    ]
    return manifest


def _own_version(session: Session, detail: dict, manifest: Manifest | None) -> None:
    """This dp-instance's version, the newest published, and the one the release `main` is on
    names, which `self update --to` installs."""
    try:
        newest = next(reversed(session.releases.tools()), None)
    except Stop:
        newest = None
    tool = dp_instance_entry(manifest.text, manifest.origin) if manifest is not None else None
    detail["dp_instance"] = {
        "installed": installed.version(),
        "newest": newest,
        "offered": tool.version if tool is not None else None,
        "minimum": bool(tool and tool.minimum),
        "platform_version": manifest.platform_version if manifest is not None else None,
    }


def _runs(
    session: Session,
    detail: dict,
    recorded: dict,
    copies: dict[str, Path],
    commits: dict[str, str],
) -> applied.Outputs:
    """Record what the platform runs, as the header says it, what is merged and not applied and
    what an apply left; the Component Outputs, read once."""
    instance, releases = session.instance, session.releases
    reads = running.reader(instance, releases, recorded, session.stored) if recorded else None
    outputs = applied.attempt(instance, reads, copies) if reads is not None else applied.Outputs()
    detail["platform"] = running.said(instance, releases, reads, outputs, copies, session.stored)
    detail["merged"] = running.merged(instance, reads, outputs, copies, commits)
    detail["left_to_apply"] = running.left(
        instance, reads, outputs, detail["merged"], copies, commits
    )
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
    session: Session,
    detail: dict,
    recorded: dict,
    copies: dict[str, Path],
    manifest: Manifest | None,
) -> None:
    """Record each template source `main` runs, a commit no published release holds and the
    release or candidate it is built on doesn't name: the ref it was taken from, who merged it and
    the commit that release has, if any. With that release not stored, each template a stored
    source `main` is read from names."""
    detail["sources"] = []
    releases = session.releases
    # On a published release, as a client's instance always is, no other manifest is fetched.
    if manifest is not None and published(manifest.origin):
        return
    if not recorded or all(releases.released(key, item.commit) for key, item in recorded.items()):
        return
    try:
        found = targets.resolve(releases, recorded, session.stored)
        base = found.base if found is not None else None
        if base is not None:
            differing = {
                key: item for key, item in recorded.items() if base.sources.get(key) != item.commit
            }
        elif found is not None:
            named = {
                template
                for entry in found.through
                for template in (*entry.refs, *sourced(entry.manifest.origin))
            }
            differing = {key: item for key, item in recorded.items() if key in named}
        else:
            differing = recorded
        urls = {key: session.instance.components[key].remote for key in copies}
        listed = sources.on_main(session, releases, differing, copies, urls)
        detail["sources"] = sources.status_lines(listed, session.stored(), base)
        detail["sources_release"] = targets.title(base) if base is not None else None
    except Stop as stop:
        detail["sources_unread"] = stop.message


def _earlier_change(session: Session, detail: dict) -> None:
    """The change dp-instance 8.0.0 recorded, while a pull request of it is open or a Platform
    Upgrade of it is partly merged, the rest closed, read whoever holds the run lock; None when
    there is neither, or it can't be read."""
    detail["earlier_change"] = None
    try:
        located = session.located()
        found = runs.earlier_change(
            session, (located.earlier_change() if located.ready() else None) or {}
        )
    except Stop:
        return
    if found is None:
        return
    partly = runs.earlier_partly(found)
    if not found.open and not partly:
        return
    detail["earlier_change"] = {
        "title": found.found.get("title"),
        "branch": found.key,
        "stage": runs.PARTLY_MERGED if partly else runs.IN_REVIEW,
        "pull_requests": [
            {"url": item["url"], "state": found.states.get(item["url"])}
            for item in found.found.get("pull_requests") or []
            if partly or found.states.get(item["url"]) == "open"
        ],
    }


def _behind(session: Session, detail: dict) -> None:
    """Each component an apply of one component left behind an output that changed, as the
    shared state records it, read whoever holds the run lock; none when it can't be read."""
    detail["behind"] = {}
    try:
        if detail["shared_state"] is None:
            detail["behind"] = session.located().behind()
    except Stop:
        pass


def _adoption(
    session: Session,
    detail: dict,
    manifest: Manifest | None,
    copies: dict[str, Path],
    aggregate: dict | None,
) -> None:
    """Each Managed Repository's Adoption PR still to merge or release, read now from its
    component. The Completion Check passes only once each is merged and released.

    Only a component the Component Outputs record is asked, when they are read: one not deployed
    yet has no Adoption PR."""
    detail["adoption_read"], detail["adoption_prs"] = "now", []
    deployed = applied.registered(aggregate) if aggregate is not None else None
    try:
        if manifest is not None and copies:
            detail["adoption_prs"] = adoption.outstanding(
                adoption.read(session.instance, manifest, copies, deployed)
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
        # The apply's walk, in order, by which a step's place in it is known.
        detail["walk"] = list(last.data.get("steps") or {})


def _shared(session: Session, detail: dict) -> lock.Holder | None:
    """Who holds the run lock. Before the state account exists, or without the shared state's
    container, nothing does."""
    detail["shared_state"] = None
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
            return None
        held = lock.held(found)
        # A command can lock this shared state, so status takes the lock briefly to read main.
        detail["lockable"] = True
    except Stop as stop:
        detail["shared_state"] = f"not read: {stop.message}"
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
    manifest: Manifest | None,
    recorded: dict,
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
    members = {item.key: item.components for item in manifest.order} if manifest is not None else {}
    repositories = []
    for item in session.instance.repositories:
        found: dict = {"repository": item.name, "name": gitops.parse_repository_url(item.remote)[1]}
        template = item.template
        source = recorded.get(template)
        if source is not None:
            found["template"] = source.repository.rsplit("/", 1)[-1]
            version = template_version(copies[template])
            found.update(
                {"template_version": version}
                if version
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


def _instance(session: Session, detail: dict, unread: str | None) -> None:
    """Read the versions, the repositories and the branches under way from `main` on GitHub,
    in dp-instance's own copies, and what the platform runs.

    While another command holds the run lock, only the shared state is read, and ``unread`` says
    why the rest isn't.
    """
    instance = session.instance
    commits: dict[str, str] = {}
    copies: dict[str, Path] = {}
    recorded: dict = {}
    manifest = None
    try:
        if unread is not None:
            raise Stop("failed", unread.removeprefix("not read: "))
        commits, copies = places.mains(instance)
        recorded = places.records(copies)
        manifest = _versions(session, detail, recorded)
        if manifest is None:
            raise targets.part_merged(recorded)
    except Stop as stop:
        # A release this dp-instance can't read is shown by the stop, which names the one that can.
        said = stop.message if stop.detail.get("reason") == UNREAD else f"unknown: {stop.message}"
        detail["release_unknown"] = unread or said
    _own_version(session, detail, manifest)
    outputs = _runs(session, detail, recorded, copies, commits)
    aggregate, why = outputs.found, outputs.stop.message if outputs.stop is not None else None
    _repositories(session, detail, manifest, recorded, copies, aggregate)
    _listed_differences(session, detail, copies)
    _branches(session, detail, copies)
    _sources(session, detail, recorded, copies, manifest)
    _earlier_change(session, detail)
    _pending(session, detail, aggregate, why or unread, commits)
    _behind(session, detail)
    _adoption(session, detail, manifest, copies, aggregate)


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


def _show_changes(screen: Screen, detail: dict) -> None:
    """What is merged and not applied, dp-instance's open pull requests, each template source
    `main` runs, then what earlier dp-instance versions left."""
    merged = detail["merged"].lines()
    screen.section(running.MERGED, merged)
    screen.blank()
    if detail.get("branches_unread"):
        screen.labelled("Open pull requests:", f"not read: {detail['branches_unread']}")
    screen.section(
        "Open pull requests:",
        [
            Text.assemble(
                f"{item['branch']}  ", link(item["url"], item["url"]), f"  by {item['by']}"
            )
            for item in detail["branches"]
        ],
    )
    if detail.get("sources_unread"):
        screen.labelled("Sources:", f"not read: {detail['sources_unread']}")
    screen.section(
        "Sources:",
        [Text(_source_said(item, detail.get("sources_release"))) for item in detail["sources"]],
    )
    earlier = detail["earlier_change"]
    if earlier is not None:
        partly = earlier["stage"] == runs.PARTLY_MERGED
        screen.section(
            f"Opened by dp-instance 8.0.0, {earlier['title'] or earlier['branch']} "
            f"({earlier['stage']}):",
            [
                *(
                    Text.assemble("- ", link(item["url"], item["url"]), f" ({item['state']})")
                    for item in earlier["pull_requests"]
                ),
                Text(
                    "Reopen and merge each closed one before `prepare` or `apply`."
                    if partly
                    else "Merge or close them before `prepare` or `apply`."
                ),
            ],
        )
    unread = detail.get("branches_unread")
    none = not detail["branches"] and not earlier and not merged
    none = none and not detail["left_to_apply"] and not detail["behind"]
    # What is merged and not applied is known only once the Component Outputs are read.
    if none and not unread and detail["pending"] is not None:
        screen.note(NO_CHANGE)


def _source_said(item: dict, release_named: str | None) -> str:
    """A source's line: its template, commit, ref, who merged it and the commit of the release it
    is built on, ``release_named``, None when that isn't stored."""
    ref = f", from {item['ref']}" if item["ref"] else ""
    if item["release_commit"]:
        release = f"the release has {item['release_commit']}"
    elif release_named is not None:
        release = "the release doesn't name it"
    else:
        release = "the release it is built on isn't stored"
    return f"{item['template']}  {item['commit']}{ref}, by {item['by']}; {release}"


def _show_left(screen: Screen, detail: dict) -> None:
    """How the last apply from `main` stopped partway and what it left, where this workstation's
    last apply stopped and went past while a component is pending, and each Adoption PR still to
    merge or release."""
    walk = detail.get("walk") or []

    def named(step: str) -> str:
        return step_name(walk.index(step) + 1 if step in walk else 0, step)

    screen.blank()
    if detail.get("pending_unread"):
        screen.labelled("Left to apply:", f"not checked: {detail['pending_unread']}")
    screen.section("Left to apply:", [Text(f"- {key}") for key in detail["left_to_apply"]])
    screen.section(
        NOT_AT_MAIN,
        grouped((key, name) for key, names in detail["behind"].items() for name in names),
    )
    if detail["pending"]:
        if detail["stopped_at"]:
            screen.section("Last apply here stopped at:", [Text(named(detail["stopped_at"]))])
        past = [Text(f"- {named(step)}") for step in detail["went_past"]]
        screen.section("Last apply here went past:", past)
    if detail.get("adoption_unread"):
        screen.labelled("Adoption PR:", f"not read now: {detail['adoption_unread']}")
    for item in detail["adoption_prs"]:
        left = Text(f"{adoption.left(item).capitalize()} it.")
        screen.section(f"Adoption PR ({item['state']}):", [link(item["url"], item["url"]), left])
    if detail["adoption_prs"]:
        screen.section("Left open:", [Text(line) for line in LEFT_OPEN])


def _show_releases(screen: Screen, detail: dict) -> None:
    """The releases to move to, and this dp-instance beside the one the release names."""
    screen.blank()
    if detail.get("release_unknown"):
        screen.labelled("Release:", detail["release_unknown"])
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
    lockable = detail.pop("lockable", False)
    if holder is not None:
        _instance(session, detail, f"not read while {holder.describe()}")
        # What the holder's header said as it started, in place of what can't be read.
        if holder.platform:
            detail["platform"] = holder.platform
    elif not lockable:
        # With no shared state yet, no command can hold the lock, so nothing else uses main's
        # copies meanwhile; status doesn't create the shared state.
        _instance(session, detail, None)
    else:
        try:
            with session.locked("status", waits=False):
                _instance(session, detail, None)
        except Stop as stop:
            _instance(session, detail, f"not read: {stop.message}")
    own = detail["dp_instance"]["installed"] or "a local copy, not a published version"
    screen.header(instance.key, detail["platform"], f"dp-instance {own}")
    screen.blank()
    _show_held(screen, detail)
    _show_changes(screen, detail)
    _show_left(screen, detail)
    _show_releases(screen, detail)
    _show_last_run(screen, detail["last_run"], last)
    _show_repositories(screen, detail)
    screen.read()
    detail.update(detail.pop("merged").describe())
    del detail["left_to_apply"]
    return Result("status", NO_CHANGES, None, detail)
