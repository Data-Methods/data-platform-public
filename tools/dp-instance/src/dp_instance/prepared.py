"""The local change: `.dp-instance/prepared.json`, which `prepare` writes as it ends.

`plan` plans its commits until `main` holds them, and an apply that finishes removes the file.
`prepare` builds the change again each time, and reads of the file only which change it is and the
commits it added. It looks like this:

    {"schema_version": 1, "kind": "configuration", "target": null, "branch": "platform-change",
     "title": "...", "manifest": null, "candidate": null, "start": null, "notes": [],
     "repositories": {"<repository>": {"commit": "<sha>", "lease": "",
                                       "added": [{"commit": "<sha>", "subject": "..."}],
                                       "left_out": [], "restored": [], "removed": []}},
     "run": "...", "by": "...", "at": "..."}

A file that doesn't match this field by field is refused, and so is a branch that isn't the
change's own, so nothing in the file can become a Git option. Of a repository only its commit is
required, and `start`, `notes`, `run`, `by` and `at` may be absent.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import gitops, places, record
from .instance import Instance
from .outcome import failed

FILE = "prepared.json"
SCHEMA_VERSION = 1
# The ref in each prepare copy that keeps its commit of the local change.
KEPT = "refs/dp-instance/local"
# A Configuration Change's name, from which its branch and pull requests are named.
CHANGE = "Platform change"
# A change's branch (`branch_of`).
CHANGE_BRANCH = re.compile(r"platform-(change|\d{4}\.\d+(\.\d+)?)")


@dataclass(frozen=True)
class Repository:
    """One repository of a local change."""

    # The commit on the change's branch, in the prepare copy.
    commit: str
    # GitHub's branch when the change was built, which the push leases; empty when it had none.
    lease: str = ""
    # The commits of your branch it added, in order, each `{"commit", "subject"}`.
    added: tuple[dict, ...] = ()
    # Your uncommitted edits, which it left out.
    left_out: tuple[str, ...] = ()
    # Files the upgrade put back over a hand edit, and files it removed; a hand-edited file the
    # template no longer ships is in both.
    restored: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    def describe(self) -> dict:
        return {
            "commit": self.commit,
            "lease": self.lease,
            "added": list(self.added),
            "left_out": list(self.left_out),
            "restored": list(self.restored),
            "removed": list(self.removed),
        }


@dataclass(frozen=True)
class Prepared:
    kind: str
    target: str | None
    branch: str
    title: str
    # Each repository the change touches, by its key.
    repositories: dict[str, Repository]
    # A candidate's manifest, kept here because no release tag holds it.
    manifest: str | None = None
    # The run that prepared it, who and when.
    run: str | None = None
    by: str | None = None
    at: str | None = None
    # The candidate's manifest file's name, `candidate-36.json`, by which every header names it.
    candidate: str | None = None
    # An upgrade's start, as `Platform 2026.9.0, candidate 22`, and its release notes' Platform
    # Versions, which its pull requests name.
    start: str | None = None
    notes: tuple[str, ...] = ()

    @property
    def commits(self) -> dict[str, str]:
        """Each repository's commit on the change's branch."""
        return {key: item.commit for key, item in self.repositories.items()}

    def describe(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": self.kind,
            "target": self.target,
            "branch": self.branch,
            "title": self.title,
            "manifest": self.manifest,
            "candidate": self.candidate,
            "start": self.start,
            "notes": list(self.notes),
            "repositories": {key: item.describe() for key, item in self.repositories.items()},
            "run": self.run,
            "by": self.by,
            "at": self.at,
        }


def _text(value: object) -> str:
    if isinstance(value, str) and value:
        return value
    raise ValueError


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _commit(value: object) -> str:
    if isinstance(value, str) and gitops.COMMIT.fullmatch(value):
        return value
    raise ValueError


def _names(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError
    return tuple(_text(item) for item in value)


def _added(value: object) -> tuple[dict, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError
    return tuple(
        {"commit": _commit(item.get("commit")), "subject": str(item.get("subject") or "")}
        for item in value
    )


def _repository(item: object) -> Repository:
    if not isinstance(item, dict):
        raise ValueError
    lease = item.get("lease") or ""
    return Repository(
        _commit(item.get("commit")),
        _commit(lease) if lease else "",
        _added(item.get("added")),
        _names(item.get("left_out")),
        _names(item.get("restored")),
        _names(item.get("removed")),
    )


def branch_of(kind: str, target: str | None) -> str:
    """The branch of a change of this kind and target: `platform-<version>` for an upgrade,
    `platform-change` for a Configuration Change."""
    return gitops.run_branch(f"Platform {target}" if kind == "upgrade" else CHANGE)


def read(instance: Instance) -> Prepared | None:
    """The local change, or None when there is none.

    It waits out a write that is replacing the file. A file it can't read stops the run.
    """
    path = instance.state / FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(record.read_text(path))
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError
        repositories = data["repositories"]
        if not isinstance(repositories, dict) or not repositories:
            raise ValueError
        found = Prepared(
            _text(data["kind"]),
            _optional_text(data.get("target")),
            _text(data["branch"]),
            _text(data["title"]),
            {_text(key): _repository(item) for key, item in repositories.items()},
            _optional_text(data.get("manifest")),
            _optional_text(data.get("run")),
            _optional_text(data.get("by")),
            _optional_text(data.get("at")),
            _optional_text(data.get("candidate")),
            _optional_text(data.get("start")),
            _names(data.get("notes")),
        )
        if found.branch != branch_of(found.kind, found.target):
            raise ValueError
        return found
    except (OSError, ValueError, KeyError, AttributeError):
        raise failed(
            f"{path.name} in {instance.state.name}/ isn't a prepared change dp-instance reads."
        ) from None


def missing(instance: Instance, found: Prepared) -> list[str]:
    """Each repository whose prepare copy no longer holds its commit."""
    return [
        key
        for key, item in found.repositories.items()
        if not gitops.is_checkout_root(copy := instance.own(places.PREPARE, key))
        or not places.has(copy, item.commit)
    ]


def brought(instance: Instance, found: Prepared, copies: dict[str, Path]) -> dict[str, str]:
    """Each repository's commit of the local change, brought into ``copies``; a repository the map
    no longer holds, or whose commit its copy no longer holds, is left out."""
    held = {}
    for key, commit in found.commits.items():
        if key not in copies:
            continue
        source = instance.own(places.PREPARE, key)
        for ref in (f"refs/heads/{found.branch}", KEPT):
            gitops.git("fetch", "--quiet", "--", str(source), ref, cwd=copies[key], check=False)
        if places.has(copies[key], commit):
            held[key] = commit
    return held


def ahead(
    instance: Instance, found: Prepared, copies: dict[str, Path], mains: dict[str, str]
) -> dict[str, str]:
    """Each repository's commit of the local change that ``mains`` don't hold, brought into
    ``copies``."""
    return {
        key: commit
        for key, commit in brought(instance, found, copies).items()
        if gitops.unmerged(copies[key], mains[key], commit)
    }


def files(instance: Instance, found: Prepared, mains: dict[str, str]) -> dict[str, dict[str, int]]:
    """How many files the local change adds, changes and removes in each repository whose prepare
    copy holds it, since the `main` it was built on: one of ``mains`` in a repository GitHub
    doesn't have yet."""
    counted = {}
    gone = missing(instance, found)
    for key, commit in found.commits.items():
        if key in gone:
            continue
        copy = instance.own(places.PREPARE, key)
        main = "refs/remotes/origin/main" if places.fetched_before(copy) else mains.get(key, "")
        base = gitops.git("merge-base", main, commit, cwd=copy, check=False)
        if base.ok:
            counted[key] = gitops.file_counts(copy, base.stdout.strip(), commit)
    return counted


def write(instance: Instance, found: Prepared) -> None:
    """Write the local change in place of any other.

    The file is replaced whole, so a reader sees the old change or the new one, never part of
    either. On Windows the replace waits out another program briefly holding the file open.
    """
    path = instance.state / FILE
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(found.describe(), indent=2) + "\n", encoding="utf-8")
    record.replace(temporary, path)


def remove(instance: Instance) -> None:
    """Remove the local change, as an apply that finished does."""
    (instance.state / FILE).unlink(missing_ok=True)
