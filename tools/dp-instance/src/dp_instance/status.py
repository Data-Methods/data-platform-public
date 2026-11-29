"""`dp-instance` alone, or `status`: where the instance stands, planning nothing.

It states facts and suggests nothing: what the platform runs, what is under way, such as who holds
the run lock, each change and what an apply left, the releases to move to, the last run, then each
repository with its template's version and its components. It reads each repository's
`main` from GitHub into dp-instance's own copies, never your checkouts, holding the run lock
briefly so no other command uses them meanwhile; while another command holds the lock, it reads
only the open change. The only commands it starts are the Azure CLI's token and read-only
component commands: the first repository's `outputs aggregate` and each component's
`repo adoption`. It reads no declaration, so it still works on an instance at a release this
dp-instance only upgrades from. It asks nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path

from rich.text import Text

from . import (
    adoption,
    applied,
    generated,
    github,
    gitops,
    installed,
    lock,
    places,
    prepared,
    record,
    running,
    runs,
    self_update,
    targets,
)
from .instance import (
    COMPONENTS,
    INFRASTRUCTURE,
    SourceRecord,
    listed_components,
    template_version,
)
from .manifest import Manifest, family, minimum_of, version_key
from .outcome import NO_CHANGES, UNREAD, Result, Stop
from .screen import GAP, Screen, grouped, link
from .session import Session
from .shared import CONTAINER
from .walk.plan_pass import step_name

# What status says of a release `main` records that this dp-instance upgrades from.
UPGRADES_ONLY = "This dp-instance upgrades it and doesn't run it."
# What status says when there is no change, local or the instance's.
NO_CHANGE = "No change."
# What follows a Template Repository Key in its Release Repository's name.
TEMPLATE = "-template"
# What status says of the Adoption PRs left open.
LEFT_OPEN = (
    "No run waits for these.",
    "The Completion Check, dp-instance plan --main ending with no changes, passes once each is merged and "
    "released.",
)


def _versions(session: Session, detail: dict, recorded: dict) -> None:
    """Record where the records say the instance stands, the release to upgrade to, the releases
    published after it, and which of them this dp-instance can't read.

    A release this dp-instance only upgrades from is never offered as the upgrade or listed as
    published after: a required stop at one is named with the newest dp-instance that runs it. On
    candidate commits whose Platform Version is unknown, the newest published release is named
    instead, since an earlier one would take the instance back.
    """
    releases = session.releases
    current = targets.standing(session.instance, releases, recorded)
    detail["current"] = targets.current_version(current, releases)
    detail["platform_version"] = current.version
    release = None
    if current.version:
        release = targets.next_release(releases, current.version)
    elif current.canary:
        detail["candidate_of"] = current.candidate
        detail["candidate"] = (
            targets.candidate_number(current.manifest) if current.manifest is not None else None
        )
        if current.candidate is None:
            detail["newest_published"] = next(reversed(releases.published()), None)
        else:
            release = releases.latest_of(family(current.candidate))
    detail["upgrade_available"] = release
    start = current.version or detail.get("candidate_of")
    reads = {
        version: releases.unread(version) is None
        for version in releases.published()
        if version in (current.version, release)
        or (
            start is not None
            and version_key(version) > version_key(start)
            and not releases.older(version)
        )
    }
    detail["unread"] = [version for version, read in reads.items() if not read]
    # Whether the release `main` records needs another dp-instance: one this dp-instance doesn't
    # read, or is older than the minimum of.
    document = releases.document(current.version) if current.version else {}
    detail["needs_newer"] = current.version in detail["unread"] or installed.below(
        minimum_of(document)
    )
    detail["releases"] = [
        {"version": version, "reads": read}
        for version, read in reads.items()
        if start is not None and version_key(version) > version_key(start)
    ]


def _own_version(session: Session, detail: dict, recorded: dict) -> None:
    """This dp-instance's version, the newest published, and the one `self update` installs: the
    newest that runs the release Infrastructure's record on `main` names."""
    try:
        newest = next(reversed(session.releases.tools()), None)
        offered = self_update.main_runner(session.releases, recorded.get(INFRASTRUCTURE))[0]
    except Stop:
        newest = offered = None
    detail["dp_instance"] = {"installed": installed.version(), "newest": newest, "offered": offered}


def _runs(
    session: Session,
    detail: dict,
    given: list[Manifest],
    recorded: dict,
    copies: dict[str, Path],
    commits: dict[str, str],
) -> applied.Outputs:
    """Record what the platform runs, as the header says it, what is merged and not applied and
    what an apply left; the Component Outputs, read once."""
    instance, releases = session.instance, session.releases
    reads = running.reader(instance, releases, recorded, given) if recorded else None
    outputs = applied.attempt(instance, reads, copies) if reads is not None else applied.Outputs()
    detail["platform"] = running.said(instance, releases, reads, outputs, copies, given)
    detail["merged"] = running.merged(instance, reads, outputs, copies, commits)
    detail["left_to_apply"] = running.left(
        instance, reads, outputs, detail["merged"], copies, commits
    )
    return outputs


def _edits(
    session: Session,
    detail: dict,
    copies: dict[str, Path],
    commits: dict[str, str],
    branch: str | None,
) -> None:
    """What your checkouts hold that isn't part of the change: each repository's files not
    committed, by count, and its commits that neither `main` on GitHub nor the change holds."""
    try:
        here = prepared.read(session.instance)
    except Stop:
        here = None
    local = prepared.brought(session.instance, here, copies) if here is not None else None
    found = places.edits(session.instance, commits, branch, local)
    components = session.instance.components
    detail["edits"] = [components[key].template for key in found]
    detail["checkouts"] = [
        {"repository": components[key].stored, "files": len(names), "commits": ahead}
        for key, (names, ahead) in found.items()
    ]


def _on_merged(
    session: Session, detail: dict, commits: dict[str, str], known: dict[str, str]
) -> None:
    """Record each checkout still on a change's branch whose commits `main` on GitHub holds, or,
    with no local upgrade, on a branch of an upgrade `main` isn't on, where `prepare` stops."""
    detail["on_merged"] = []
    upgrading = (detail["prepared"] or {}).get("kind") == "upgrade"
    for key, main in commits.items():
        item = session.instance.components[key]
        branch = gitops.branch(item.path)
        if branch in (None, "main"):
            continue
        copy = session.instance.own(places.APPLY, key)
        gitops.git("fetch", "--quiet", str(item.path), "HEAD", cwd=copy)
        # A branch with no commit of its own is one just made, not one that merged.
        own = gitops.commits(copy, main, "FETCH_HEAD")
        left = gitops.unmerged(copy, main, "FETCH_HEAD")
        record = SourceRecord.read(copy, main)
        found = generated.read(copy, left) if not upgrading else {}
        dropped = any(
            not set(each.templates) <= {record and record.commit, known.get(key)}
            for each in found.values()
        )
        named = prepared.CHANGE_BRANCH.fullmatch(branch) is not None
        if own and (dropped or (named and not left)):
            said = "of an upgrade main isn't on" if dropped else "which is merged"
            detail["on_merged"].append({"repository": key, "branch": branch, "said": said})


def _open_change(
    session: Session,
    detail: dict,
    copies: dict[str, Path],
    commits: dict[str, str],
    manifest: Manifest | None,
    outputs: applied.Outputs,
) -> tuple[str | None, dict[str, str]]:
    """Record the recorded change with each pull request's state and the change's stage, and
    return its branch while a pull request is open, and the template commits an upgrade of it
    brings each repository to."""
    detail["open_change"] = None
    try:
        found = session.located().change() if session.located().ready() else None
        if found is None:
            return None, {}
        pulls = {
            item["url"]: github.pull_request(session.instance.root, item["url"])
            for item in found.get("pull_requests") or []
        }
    except Stop as stop:
        detail["open_change_unread"] = stop.message
        return None, {}
    states = {url: item["state"] for url, item in pulls.items()}
    listed = [
        {**item, "state": states[item["url"]], "head": pulls[item["url"]]["head"]}
        for item in found.get("pull_requests") or []
    ]
    heads = {
        item["repository"]: item["head"]
        for item in listed
        if item["state"] == "open"
        and item["repository"] in copies
        and places.has(copies[item["repository"]], item["head"])
    }
    open_now = [item for item in listed if item["state"] == "open"]
    # An upgrade partly merged waits for its closed pull requests; a Configuration Change applies
    # what merged.
    closed = (
        [item for item in listed if item["state"] == "closed"]
        if not open_now
        and found.get("kind") == "upgrade"
        and any(item["state"] == "merged" for item in listed)
        else []
    )
    named = {
        url: item["merge_commit"] if states[url] == "merged" else None
        for url, item in pulls.items()
    }
    # Without `main`, as while another command holds the run lock, GitHub's word is taken.
    into = runs.merged_into(found, named, copies, commits) if copies else named
    repositories = {item["url"]: item.get("repository") or "" for item in listed}
    held = {url: (repositories[url], commit) for url, commit in into.items() if commit}
    holds = running.holding(session.instance, manifest, outputs, copies, held)
    applying = (detail.get("lock") or {}).get("command") == "apply"
    stage = runs.stage(found, states, into, holds, applying)
    line = ("Running" if applying else found.get(runs.STOPPED)) if stage == runs.APPLYING else None
    detail["open_change"] = {
        "title": found.get("title"),
        "by": next((item["author"] for item in pulls.values()), None),
        "branch": found.get("branch"),
        "pull_requests": listed,
        "open": open_now,
        "closed": closed,
        "stage": stage,
        "line": line,
        "behind": running.behind(copies, heads, commits),
    }
    return found.get("branch") if open_now else None, runs.known(session, found)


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


def _last_run(session: Session, detail: dict) -> None:
    """This workstation's last run of any kind, and how it ended.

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
        return
    said = (found.data.get("stop") or {}).get("message") or (found.data.get("result") or {}).get(
        "message"
    )
    detail["last_run"] = {
        "run": found.id,
        "kind": found.kind,
        "goal": found.data.get("goal"),
        "status": found.status,
        "message": said,
    }


def _prepared(
    session: Session, detail: dict, copies: dict[str, Path], commits: dict[str, str]
) -> None:
    """Record the change `plan` plans and `prepare --and-open` opens, which is local until `main`
    holds it all."""
    instance = session.instance
    detail["prepared"] = None
    try:
        found = prepared.read(instance)
        if found is None:
            return
        # Without `main`, as while another command holds the run lock, what it holds isn't known.
        whole = found.repositories.keys() <= copies.keys()
        ahead = (
            prepared.ahead(instance, found, copies, commits)
            if whole and not prepared.missing(instance, found)
            else None
        )
        detail["prepared"] = {
            "kind": found.kind,
            "target": found.target,
            "branch": found.branch,
            "title": found.title,
            "repositories": sorted(found.repositories),
            "stage": None if ahead == {} else runs.LOCAL,
            "ahead": sorted(found.repositories if ahead is None else ahead),
            "behind": running.behind(copies, ahead or {}, commits),
            "files": prepared.files(instance, found, commits),
            "folders": {
                key: session.relative(instance.own(places.PREPARE, key))
                for key in found.repositories
            },
        }
    except Stop as stop:
        detail["prepared_unread"] = stop.message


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

    A record an older release wrote names the Template Version itself, which is used when `main`
    holds none.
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
            version = template_version(copies[template]) or source.version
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
    """Read the versions, the repositories and the changes under way from `main` on GitHub, in
    dp-instance's own copies, and what the platform runs.

    While another command holds the run lock, only the open change is read, and ``unread`` says
    why the rest isn't.
    """
    instance = session.instance
    commits: dict[str, str] = {}
    copies: dict[str, Path] = {}
    recorded: dict = {}
    manifest = None
    try:
        # The open change's candidate, which `main` can hold with no run of it here.
        given = session.candidates()
    except Stop:
        given = []
    try:
        if unread is not None:
            raise Stop("failed", unread.removeprefix("not read: "))
        commits, copies = places.mains(instance)
        recorded = places.records(copies)
        _versions(session, detail, recorded)
        manifest = targets.manifest_of(instance, session.releases, recorded, given=tuple(given))
        detail["upgrades_only"] = manifest.older
    except Stop as stop:
        # A release this dp-instance can't read is still shown as where the instance stands.
        if stop.detail.get("reason") != UNREAD:
            detail["release_unknown"] = unread or f"unknown: {stop.message}"
    _own_version(session, detail, recorded)
    outputs = _runs(session, detail, given, recorded, copies, commits)
    aggregate, why = outputs.found, outputs.stop.message if outputs.stop is not None else None
    _repositories(session, detail, manifest, recorded, copies, aggregate)
    _listed_differences(session, detail, copies)
    branch, known = _open_change(session, detail, copies, commits, manifest, outputs)
    _prepared(session, detail, copies, commits)
    _pending(session, detail, aggregate, why or unread, commits)
    _adoption(session, detail, manifest, copies, aggregate)
    _edits(session, detail, copies, commits, branch)
    _on_merged(session, detail, commits, known)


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


def _show_change(screen: Screen, change: dict, rows: Iterable[tuple[str, str | Text]]) -> None:
    """A change with its stage, its title and who opened it, how its apply goes, each
    repository's facts, then what it lacks of `main`."""
    by = f", by {change['by']}" if change.get("by") else ""
    said = [Text(change["line"])] if change.get("line") else []
    lines = [Text(f"{change['title'] or ''}{by}"), *said, *grouped(rows)]
    if change["behind"]:
        local = change["stage"] == runs.LOCAL
        lines.append(Text(running.behind_said(change["behind"], local), style="orange1"))
    screen.section(f"Change ({change['stage']}):", lines)


def _pull_request_said(item: dict) -> str:
    """What a pull request's line says after its URL."""
    if item["state"] != "open":
        return f" ({item['state']})"
    differs = item.get("pushed") and item["head"] != item["pushed"]
    return " (not at the commit pushed)" if differs else ""


def _show_changes(screen: Screen, detail: dict) -> None:
    """What is merged and not applied, the instance's change with its pull requests, then this
    workstation's, with its files, when it isn't the instance's."""
    merged = detail["merged"].lines()
    screen.section(running.MERGED, merged)
    screen.blank()
    change, local = detail["open_change"], detail["prepared"]
    stage = change["stage"] if change is not None else None
    if detail.get("open_change_unread"):
        screen.labelled("Change:", f"not read: {detail['open_change_unread']}")
    elif change is not None and stage is not None:
        rows = [
            (
                item.get("repository") or "",
                Text.assemble(link(item["url"], item["url"]), _pull_request_said(item)),
            )
            for item in change["pull_requests"]
        ]
        _show_change(screen, change, rows)
    if detail.get("prepared_unread"):
        screen.labelled("Change:", f"not read: {detail['prepared_unread']}")
    elif local is not None and local["stage"] is not None:
        counts = {key: gitops.counts_said(found) for key, found in local["files"].items()}
        _show_change(
            screen,
            local,
            [
                (key, fact)
                for key in local["ahead"]
                for fact in (counts.get(key), local["folders"][key])
                if fact
            ],
        )
    unread = detail.get("open_change_unread") or detail.get("prepared_unread")
    none = stage is None and (local is None or local["stage"] is None)
    none = none and not merged and not detail["left_to_apply"]
    # What is merged and not applied is known only once the Component Outputs are read.
    if none and not unread and detail["pending"] is not None:
        screen.note(NO_CHANGE)


def _show_left(screen: Screen, detail: dict) -> None:
    """What an apply that stopped partway left, where this workstation's last apply stopped and
    went past while a component is pending, and each Adoption PR still to merge or release."""
    walk = detail.get("walk") or []

    def named(step: str) -> str:
        return step_name(walk.index(step) + 1 if step in walk else 0, step)

    screen.blank()
    if detail.get("pending_unread"):
        screen.labelled("Left to apply:", f"not checked: {detail['pending_unread']}")
    screen.section("Left to apply:", [Text(f"- {key}") for key in detail["left_to_apply"]])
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
    """The releases to move to, and this dp-instance beside the newest published."""
    screen.blank()
    if detail.get("release_unknown"):
        screen.labelled("Release:", detail["release_unknown"])
    needs, offered = detail.get("needs_newer"), detail["dp_instance"]["offered"]
    if detail.get("upgrades_only") or needs:
        screen.labelled("Release:", f"main records {detail['current']}")
        if not needs:
            screen.note(UPGRADES_ONLY)
        elif offered:
            screen.note(f"`dp-instance self update` installs dp-instance {offered}, which runs it.")
        else:
            screen.note("No published dp-instance runs it.")
    if detail.get("newest_published"):
        screen.labelled("Newest published:", detail["newest_published"])
    upgrade = detail.get("upgrade_available")
    if upgrade:
        screen.labelled("Upgrade available:", upgrade)
    others = [
        Text(f"- {item['version']}")
        for item in detail.get("releases", ())
        if item["version"] != upgrade
    ]
    screen.section("Also published:", others)
    # The release's own line names the dp-instance that runs it when this one doesn't.
    if (
        offered
        and not needs
        and not installed.at_least(detail["dp_instance"]["installed"], offered)
    ):
        screen.note(
            f"dp-instance {offered} runs this platform; `dp-instance self update` installs it."
        )


def _show_checkouts(screen: Screen, detail: dict) -> None:
    """Your checkouts' uncommitted files and unmerged commits, and those still on a merged change,
    by the repository's name."""
    facts: dict[str, list[str]] = {}
    for key, item in zip(detail["edits"], detail["checkouts"], strict=True):
        if item["files"]:
            files = f"{item['files']} uncommitted file{'s' if item['files'] != 1 else ''}"
            facts.setdefault(key, []).append(f"{files}, not part of this change")
        if item["commits"]:
            commits = f"{item['commits']} unmerged commit{'s' if item['commits'] != 1 else ''}"
            facts.setdefault(key, []).append(commits)
    for item in detail["on_merged"]:
        said = f"on {item['branch']}, {item['said']}: git switch main"
        facts.setdefault(item["repository"], []).append(said)
    screen.section(
        "Checkouts:", grouped((key, said) for key, found in facts.items() for said in found)
    )


def _show_last_run(screen: Screen, last: dict | None) -> None:
    """This workstation's last run, and how it ended."""
    if last is None:
        return
    said, word = last["message"] or "", last["status"].capitalize()
    if last["status"] == "running":
        said = "Under way, or ended without its record saying how."
    elif last["status"] != "complete" and said and not said.startswith(word):
        said = f"{word}: {said}"
    screen.section("Last run:", [Text(last["run"]), Text(said or f"{word}.")])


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
        lines.append(Text(f"{item['repository']}{GAP}{_template_said(item)}".rstrip()))
        for key, state in (item.get("components") or {}).items():
            lines.append(Text(f"- {key}" if state in (None, "active") else f"- {key} ({state})"))
    screen.section("Repositories:", lines)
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
    _last_run(session, detail)
    screen.reading("Reading the instance's repositories")
    lockable = detail.pop("lockable", False)
    if holder is not None:
        _instance(session, detail, f"not read while {holder.describe()}")
    elif not lockable:
        # With no shared state yet, no command can hold the lock, so nothing else uses main's
        # copies meanwhile; status doesn't create the shared state.
        _instance(session, detail, None)
    else:
        try:
            with session.locked("status"):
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
    _show_checkouts(screen, detail)
    _show_last_run(screen, detail["last_run"])
    _show_repositories(screen, detail)
    screen.read()
    detail.update(detail.pop("merged").describe())
    del detail["left_to_apply"]
    return Result("status", NO_CHANGES, None, detail)
