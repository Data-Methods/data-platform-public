"""What the commands read of the instance's open change and its pull requests.

A change is local or open: local while only this workstation holds it (`prepared`), and open while
a pull request of it is left to merge. Merged, it is part of what `main` holds (`running.merged`).
The shared state records one change, the latest opened, with the pull requests it opened, and
each pull request's state is asked of GitHub. A change whose pull requests were all closed without
merging stops being the open change. In a Configuration Change a closed pull request drops out, so
what merged applies. An upgrade keeps them all, because its Platform Version needs every part: one
partly merged waits for the closed ones to be reopened and merged.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TypeGuard

from . import github, gitops
from .manifest import Manifest, parse
from .outcome import Stop
from .record import records
from .session import CHANGE_MANIFEST, Session

# How every command names a change's stage.
LOCAL = "local"
OPEN = "open"
MERGING = "merging"
MERGED = "merged"
APPLYING = "applying"
# The line under the change that an apply of it stopped, in its record.
STOPPED = "stopped"


def open_change(session: Session) -> tuple[dict | None, dict[str, str]]:
    """The instance's open change and each of its pull requests' state, as GitHub answers."""
    found = session.change()
    if found is None:
        return None, {}
    states = {
        item["url"]: github.state(session.instance.root, item["url"])
        for item in found.get("pull_requests") or []
    }
    return found, states


def merge_commits(root: Path, found: dict, states: dict[str, str]) -> dict[str, str | None]:
    """Each pull request's merge commit, as GitHub names it, for those that merged."""
    return {
        item["url"]: github.pull_request(root, item["url"])["merge_commit"]
        if states.get(item["url"]) == "merged"
        else None
        for item in found.get("pull_requests") or []
    }


def merged_into(
    found: dict,
    commits: Mapping[str, str | None],
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> dict[str, str | None]:
    """Each pull request's merge commit while the `main` just fetched holds it, so one that merges
    meanwhile doesn't count yet; None for the others."""
    into: dict[str, str | None] = {}
    for item in found.get("pull_requests") or []:
        url, key = item["url"], item.get("repository") or ""
        commit = commits.get(url)
        # A commit the copy hasn't fetched isn't in `main` either.
        held = (
            commit is not None and key in copies and gitops.reaches(copies[key], mains[key], commit)
        )
        into[url] = commit if held else None
    return into


def counting(found: dict, states: Mapping[str, str]) -> list[dict]:
    """The pull requests of the change that count: none once every one was closed unmerged, else
    every one of an upgrade, and those of a Configuration Change not closed."""
    requests = found.get("pull_requests") or []
    if all(states.get(item["url"]) == "closed" for item in requests):
        return []
    return [
        item
        for item in requests
        if found.get("kind") == "upgrade" or states.get(item["url"]) != "closed"
    ]


def stage(
    found: dict,
    states: Mapping[str, str],
    into: Mapping[str, str | None],
    holds: Mapping[str, list[bool]],
    running: bool,
) -> str | None:
    """The recorded change's stage, worked out from GitHub, the lock and what is applied: open,
    merging (some merged), merged, or applying; None when no pull request of it counts.

    ``into`` names the pull requests merged into `main`, and ``holds`` whether each of their
    repository's components applied what merged. Applying is an apply holding the lock (
    ``running``), one that stopped on it, or a component behind another.
    """
    urls = [item["url"] for item in counting(found, states)]
    if not urls:
        return None
    merged = [url for url in urls if into.get(url)]
    if not merged:
        return OPEN
    if len(merged) < len(urls):
        return MERGING
    held = [holds.get(url) or [] for url in urls]
    done = [bool(each) and all(each) for each in held]
    if running or found.get(STOPPED) or (any(any(each) for each in held) and not all(done)):
        return APPLYING
    return MERGED


def upgrade_manifest(session: Session, found: dict | None) -> Manifest | None:
    """The manifest of the recorded upgrade's target: the candidate it holds, or its release;
    None for a Configuration Change, or a release this workstation doesn't have."""
    if found is None or found.get("kind") != "upgrade":
        return None
    if found.get("manifest"):
        return parse(found["manifest"], str(found.get("candidate") or CHANGE_MANIFEST))
    target = found.get("target")
    return session.releases.manifest(target) if target in session.releases.published() else None


def known(session: Session, found: dict | None) -> dict[str, str]:
    """Each repository's template commit the recorded upgrade brings it to: with what `main`
    records, the templates a generated commit can be of and not be a dropped upgrade's."""
    try:
        manifest = upgrade_manifest(session, found)
    except Stop:
        return {}
    return dict(manifest.sources) if manifest is not None else {}


def author(root: Path, found: dict) -> tuple[str, bool]:
    """Who opened the change, as GitHub names its first pull request's author, and whether that is
    the operator the GitHub CLI is signed in as."""
    url = found["pull_requests"][0]["url"]
    by = github.pull_request(root, url)["author"]
    return by, by == github.login(root, url)


def naming(found: dict, states: dict[str, str], wanted: str) -> list[str]:
    return [
        f"{item['repository']}'s {item['url']}"
        for item in found.get("pull_requests") or []
        if states.get(item["url"]) == wanted
    ]


def taken(state: Path) -> dict[str, dict[str, set[str]]]:
    """The commits this workstation's prepares put in a pull request, by their repository, each with
    its pull requests' URLs, in every form they have: as on your branch, and as each prepare wrote
    them."""
    forms: dict[str, dict[str, set[str]]] = {}
    urls: dict[str, dict[str, set[str]]] = {}
    for run in records(state, ("prepare",)):
        for repository, became in (run.data.get("became") or {}).items():
            same = forms.setdefault(repository, {})
            for old, new in became.items():
                joined = same.get(old, {old}) | same.get(new, {new})
                same.update(dict.fromkeys(joined, joined))
        for repository, request in (run.data.get("requests") or {}).items():
            commits = {
                item["commit"]
                for kind in ("added", "committed")
                for item in (run.data.get(kind) or {}).get(repository, [])
            }
            for commit in commits:
                urls.setdefault(repository, {}).setdefault(commit, set()).add(request["url"])
    found: dict[str, dict[str, set[str]]] = {}
    for repository, opened in urls.items():
        every = found.setdefault(repository, {})
        for commit, of in opened.items():
            for form in forms.get(repository, {}).get(commit, {commit}):
                every.setdefault(form, set()).update(of)
    return found


def settled(
    session: Session, found: dict | None, states: dict[str, str]
) -> tuple[dict | None, dict[str, str]]:
    """The open change once none of its pull requests is open: cleared when all were closed,
    and without its closed ones in a Configuration Change."""
    if found is None or "open" in states.values() or "closed" not in states.values():
        return found, states
    kept = counting(found, states)
    if not kept:
        session.connect().record_change(None)
        return None, {}
    if len(kept) == len(found.get("pull_requests") or []):
        return found, states
    found = {**found, "pull_requests": kept}
    session.connect().record_change(found)
    return found, {url: state for url, state in states.items() if state != "closed"}


def partly_merged(found: dict | None, states: dict[str, str]) -> TypeGuard[dict]:
    """Whether some of the open change's pull requests merged and the rest were closed."""
    return (
        found is not None
        and "open" not in states.values()
        and "merged" in states.values()
        and "closed" in states.values()
    )


def refuse_partly_merged(found: dict, states: dict[str, str], command: str) -> Stop:
    """The stop for an upgrade partly merged with the rest closed, which waits for those to be
    reopened and merged."""
    return Stop(
        "failed",
        f"{found['title']} is partly merged: "
        + "; ".join(naming(found, states, "merged"))
        + " merged, and "
        + "; ".join(naming(found, states, "closed"))
        + f" closed without merging. Reopen and merge each closed one before {command}; nothing has "
        "changed.",
        reason="partly-merged",
    )
