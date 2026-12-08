"""What earlier dp-instance versions left: the change dp-instance 8.0.0 recorded in the shared
state, `change.json`, settled as it was, and a change an earlier dp-instance prepared on this
workstation, in `prepared.json`, dropped.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import github, gitops, places, record, targets
from .instance import Instance
from .manifest import family, parse
from .outcome import Stop
from .session import Session

# How every command names a change's stage.
IN_REVIEW = "in review"
PARTLY_MERGED = "partly merged"
# The file an earlier dp-instance prepared a change in, on this workstation, and that change's
# branch: `platform-change` for a Configuration Change, `platform-<version>` for a Platform Upgrade.
PREPARED = "prepared.json"
EARLIER_BRANCH = "platform-change"
PREPARED_BRANCH = re.compile(r"platform-(change|\d{4}\.\d+(\.\d+)?)")
# How a stored manifest the change named no candidate for is named.
EARLIER_MANIFEST = "dp-instance 8.0.0's candidate"


@dataclass(frozen=True)
class EarlierChange:
    """The change dp-instance 8.0.0 recorded, with each of its pull requests' state as GitHub
    answers."""

    key: str
    found: dict
    states: dict[str, str]

    @property
    def title(self) -> str:
        return self.found.get("title") or self.key

    @property
    def open(self) -> bool:
        return "open" in self.states.values()


def states(session: Session, found: dict) -> dict[str, str]:
    """Each pull request's state, by its URL."""
    return {
        item["url"]: github.state(session.instance.root, item["url"])
        for item in found.get("pull_requests") or []
        if isinstance(item, dict) and isinstance(item.get("url"), str)
    }


def merge_commits(root: Path, found: dict, states: Mapping[str, str]) -> dict[str, str | None]:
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
    """The pull requests that count: none once every one was closed unmerged, else every one."""
    requests = found.get("pull_requests") or []
    if all(states.get(item["url"]) == "closed" for item in requests):
        return []
    return list(requests)


def partly_merged(states: Mapping[str, str]) -> bool:
    """Whether some of the pull requests merged and the rest were closed."""
    found = set(states.values())
    return "open" not in found and {"merged", "closed"} <= found


def naming(found: dict, states: Mapping[str, str], wanted: str) -> list[str]:
    return [
        f"{item['repository']}'s {item['url']}"
        for item in found.get("pull_requests") or []
        if states.get(item["url"]) == wanted
    ]


def drop_earlier_prepared(instance: Instance) -> str | None:
    """Drop the change an earlier dp-instance prepared on this workstation, in
    `.dp-instance/prepared.json`, and say so; None when there is none."""
    path = instance.state / PREPARED
    if not path.is_file():
        return None
    try:
        found = json.loads(record.read_text(path))
    except (OSError, ValueError):
        return None
    branch = found.get("branch") if isinstance(found, dict) else None
    if not isinstance(branch, str) or PREPARED_BRANCH.fullmatch(branch) is None:
        return None
    path.unlink(missing_ok=True)
    return (
        f"Dropped the change an earlier dp-instance prepared here on {branch}. Your checkouts are "
        "as they were."
    )


def earlier_change(session: Session, recorded: dict | None = None) -> EarlierChange | None:
    """The open change dp-instance 8.0.0 recorded, or ``recorded`` names, with each of its pull
    requests' state; None when there is none."""
    found = session.connect().earlier_change() if recorded is None else recorded
    if not found:
        return None
    return EarlierChange(str(found.get("branch") or EARLIER_BRANCH), found, states(session, found))


def earlier_partly(found: EarlierChange) -> bool:
    """Whether the change dp-instance 8.0.0 recorded is a Platform Upgrade partly merged, the
    rest closed."""
    return found.found.get("kind") == "upgrade" and partly_merged(found.states)


def settle_earlier(
    session: Session, copies: Mapping[str, Path], mains: Mapping[str, str]
) -> EarlierChange | None:
    """The change dp-instance 8.0.0 recorded, while it isn't ended; None once it is. It ends once
    no pull request of it is open and the `main` just fetched, ``mains``, holds what merged: its
    record is removed, the manifest of a merged candidate or Source Change stored first. A
    Platform Upgrade partly merged, the rest closed, waits for those to be reopened and merged."""
    found = earlier_change(session)
    if found is None or found.open or earlier_partly(found):
        return found
    kept = counting(found.found, found.states)
    commits = merge_commits(session.instance.root, found.found, found.states)
    into = merged_into(found.found, commits, copies, mains)
    if any(
        found.states.get(item["url"]) == "merged" and not into.get(item["url"]) for item in kept
    ):
        # GitHub merged part of it after `main` was fetched, so it isn't ended yet.
        return found
    shared = session.connect()
    if "merged" in found.states.values() and found.found.get("manifest"):
        try:
            manifest = parse(
                found.found["manifest"], found.found.get("candidate") or EARLIER_MANIFEST
            )
        except Stop:
            manifest = None
        if manifest is not None:
            resolved = targets.resolve(session.releases, places.records(copies), session.stored)
            through = resolved.through if resolved is not None else ()
            shared.add_manifest(manifest, None, family(manifest.platform_version), through)
    shared.drop_earlier_change()
    return None


def refuse_earlier(found: EarlierChange | None, command: str) -> None:
    """Stop while the change dp-instance 8.0.0 recorded isn't ended: a pull request of it open, a
    Platform Upgrade of it partly merged and the rest closed, or what merged not yet in `main`."""
    if found is None:
        return
    if earlier_partly(found):
        raise Stop(
            "failed",
            f"dp-instance 8.0.0's {found.title} is {PARTLY_MERGED}: "
            + "; ".join(naming(found.found, found.states, "merged"))
            + " merged, and "
            + "; ".join(naming(found.found, found.states, "closed"))
            + f" closed without merging. Reopen and merge each closed one before {command}; "
            "nothing has changed.",
            reason="partly-merged",
        )
    urls = [
        item["url"]
        for item in found.found.get("pull_requests") or []
        if found.states.get(item["url"]) == "open"
    ]
    if not urls:
        raise Stop(
            "failed",
            f"dp-instance 8.0.0's {found.title} merged after main was fetched. Run `{command}` again. "
            "Nothing has changed.",
            reason="earlier-change",
        )
    raise Stop(
        "failed",
        f"dp-instance 8.0.0 opened {found.title}, and its pull requests are open:\n"
        + "\n".join(f"- {url}" for url in urls)
        + f"\n\nMerge or close them, then run `{command}` again. Nothing has changed.",
        reason="earlier-change",
        pull_requests=urls,
    )
