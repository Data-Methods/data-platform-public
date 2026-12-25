"""What the platform runs, as every command's header names it, and what `main` holds that it
doesn't, which is merged and not applied.

A component's applied commit, in the Component Outputs, holds the template source record of the
release it was applied from, and `main` holds the commits merged since. Components at different
releases, as while an upgrade is part applied, name the oldest and, as where it is going, the
newest. Nothing here stops a command: what can't be read is said.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from . import active, applied, gitops, listing, places, targets
from .active import Held
from .instance import Instance, SourceRecord, enabled_components, listed_components
from .manifest import Manifest, Releases
from .outcome import Stop
from .screen import grouped

NOT_APPLIED = "Platform not applied yet"
UNKNOWN = "Platform unknown"
# What the platform runs where every template it applied is at a source, as on Data Methods'
# development instance, which runs each template's Development Repository `main`.
SOURCES = "Template sources"


def said(
    instance: Instance,
    releases: Releases,
    outputs: applied.Outputs,
    copies: Mapping[str, Path],
) -> str:
    """What the platform runs: where the records at the components' applied commits stand, or
    `Template sources` where every one is at a source. ``copies`` hold the applied commits."""
    if outputs.found is None:
        return UNKNOWN
    try:
        recorded = _recorded(instance, outputs.found, copies)
        if recorded is None:
            return UNKNOWN
        if not recorded:
            return NOT_APPLIED
        if all(item.version is None for item in recorded):
            return SOURCES
        standing = active.standing(recorded, releases)
    except Stop:
        return UNKNOWN
    return targets.named(standing) if standing.at is not None else UNKNOWN


def works_on(doing: str, manifest: Manifest, runs: str) -> str:
    """What a command works on, as its header's last line says it above the templates it takes at
    a source, with the release it goes to when the line above doesn't name it already."""
    title = targets.title(manifest)
    going = targets.UPGRADING + title.removeprefix("Platform ")
    return (
        doing if runs == title or runs.endswith(going) else f"{doing}, {targets.release(manifest)}"
    )


@dataclass(frozen=True)
class _Applied:
    """One component's applied commit: its key, its repository's template, when the map holds it,
    its commit, None for one no walk has applied, and whether it could be read."""

    key: str
    template: str | None
    commit: str | None
    read: bool


def _each(instance: Instance, copies: Mapping[str, Path], found: dict) -> list[_Applied]:
    """Each component's applied commit; a retired component, which no mapped repository holds,
    has none here."""
    commits, _ = applied.applied_commits(found)
    held = {item.key for repository in listing.of(copies) for item in repository.components}
    each = []
    for item in found.get("components") or []:
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        key = (registration.get("component") or {}).get("key")
        if key in held:
            template = applied.template_of(instance, registration)
            each.append(_Applied(key, template, commits.get(key), key in commits))
    return each


def _recorded(instance: Instance, found: dict, copies: Mapping[str, Path]) -> list[Held] | None:
    """The record each applied component's applied commit holds; None when one can't be read."""
    read: dict[tuple[str, str], Held | None] = {}
    for item in _each(instance, copies, found):
        if not item.read:
            return None
        if item.commit is None:
            continue
        if item.template is None or item.template not in copies:
            return None
        at = (item.template, item.commit)
        if at not in read:
            read[at] = active.at(copies[item.template], item.commit)
    recorded = [record for record in read.values() if record is not None]
    return None if len(recorded) < len(read) else recorded


def applied_versions(
    instance: Instance,
    found: dict,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> dict[str, tuple[str | None, str | None]]:
    """For each component whose applied commit isn't known to be its repository's `main`, the
    Platform Version its template source record names at that commit, then at `main`.

    The first is None when it can't be read, as when the record names none, the commit isn't in
    its copy or no repository here is mapped to it. A component no walk has applied isn't among
    them.
    """
    versions: dict[str, tuple[str | None, str | None]] = {}
    for item in _each(instance, copies, found):
        if item.read and item.commit is None:
            continue
        copy = copies.get(item.template or "")
        if copy is None or item.commit is None:
            versions[item.key] = (None, None)
            continue
        if item.commit == mains[item.template or ""]:
            continue
        held = SourceRecord.read(copy, item.commit) if places.has(copy, item.commit) else None
        main = SourceRecord.read(copy)
        versions[item.key] = (
            held.platform_version if held is not None else None,
            main.platform_version if main is not None else None,
        )
    return versions


# What is merged and not applied ------------------------------------------------------------

MERGED = "Merged, not applied:"
# Why no repository's merged commits are known.
NOT_READ = "the Component Outputs weren't read"
NONE_APPLIED = "nothing is applied yet"
# Why one repository's aren't: no component of it has an applied commit.
NOT_YET = "not applied yet"


@dataclass(frozen=True)
class Merged:
    """The commits `main` holds that the platform hasn't applied, oldest first in each
    repository, each `{"repository", "commit", "subject"}`, and each repository whose commits can't
    be known, `{"repository", "message"}`."""

    commits: tuple[dict[str, str], ...] = ()
    unknown: tuple[dict[str, str], ...] = ()
    # Why no repository's commits are known, as when the Component Outputs weren't read.
    unread: str | None = None

    def describe(self) -> dict:
        return {
            "merged_not_applied": list(self.commits),
            "merged_unknown": list(self.unknown),
        }

    def without(self, commits: Collection[str]) -> Merged:
        """What of it isn't one of ``commits``."""
        return Merged(
            tuple(item for item in self.commits if item["commit"] not in commits), self.unknown
        )

    def lines(self) -> list[Text]:
        """The list as every command and pull request shows it under `MERGED`."""
        return grouped(
            [
                *((item["repository"], item["subject"]) for item in self.commits),
                *((item["repository"], item["message"]) for item in self.unknown),
            ]
        )


def _enabled(copies: Mapping[str, Path]) -> frozenset[str]:
    """The components `components.json` lists enabled; none when it can't be read."""
    try:
        return enabled_components(copies)
    except Stop:
        return frozenset()


def _listed(copies: Mapping[str, Path]) -> frozenset[str]:
    """The components `components.json` lists, the only ones a walk includes; none when it can't
    be read, and then every component counts."""
    try:
        return listed_components(copies)
    except Stop:
        return frozenset()


def merged(
    instance: Instance,
    outputs: applied.Outputs,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> Merged:
    """What ``mains``, each repository's `main`, hold that the platform hasn't applied; empty, with
    why, when the Component Outputs weren't read or nothing is applied yet, as the header says."""
    if outputs.found is None:
        return Merged(unread=NOT_READ)
    try:
        repositories = listing.of(copies)
        each = _each(instance, copies, outputs.found)
    except Stop as stop:
        return Merged(unread=stop.message)
    if not any(item.commit for item in each):
        return Merged(unread=NONE_APPLIED)
    listed, enabled = _listed(copies), _enabled(copies)
    commits: list[dict[str, str]] = []
    unknown: list[dict[str, str]] = []
    for repository in repositories:
        key = repository.key
        # No walk includes a component the list leaves out, so its applied commit stays behind. One
        # listed `enabled: false` and not registered is destroyed, with nothing left to apply.
        own = [item for item in each if item.template == key and (not listed or item.key in listed)]
        if key not in copies or not (
            own or any(component.key in enabled for component in repository.components)
        ):
            continue
        try:
            commits += _since(key, copies[key], own, mains[key])
        except Stop as stop:
            unknown.append({"repository": key, "message": stop.message})
    return Merged(tuple(commits), tuple(unknown))


def _since(key: str, copy: Path, own: list[_Applied], main: str) -> list[dict[str, str]]:
    """The commits of a repository's `main` since the oldest commit applied of its components."""
    if not all(item.read for item in own):
        raise Stop("failed", "what was applied of it can't be read")
    at = {item.commit for item in own if item.commit is not None}
    if not at:
        raise Stop("failed", NOT_YET)
    missing = sorted(commit for commit in at if not places.has(copy, commit))
    if missing:
        raise Stop("failed", f"the commit applied, {missing[0][:12]}, isn't in its copy")
    # The oldest commit applied is the one the most commits follow.
    found = max((gitops.first_parents(copy, commit, main) for commit in at), key=len)
    return [{"repository": key, "commit": commit, "subject": said} for commit, said in found]


def left(
    instance: Instance,
    outputs: applied.Outputs,
    merged: Merged,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> list[str]:
    """Each component an apply that stopped partway left: one behind `main` that the merged list
    doesn't tell of, since that names no commit of its repository, or another of the repository's
    components isn't behind."""
    if outputs.found is None:
        return []
    listed = _listed(copies)
    try:
        applied_each = _each(instance, copies, outputs.found)
    except Stop:
        return []
    each = [
        item
        for item in applied_each
        if item.template in mains and (not listed or item.key in listed)
    ]
    current = [item for item in each if item.commit == mains[item.template or ""]]
    told = {item["repository"] for item in (*merged.commits, *merged.unknown)}
    told -= {item.template for item in current}
    return [item.key for item in each if item not in current and item.template not in told]


def undeployed(outputs: applied.Outputs, merged: Merged, copies: Mapping[str, Path]) -> list[str]:
    """Each component listed enabled that the Component Outputs don't record, which only an apply
    deploys, but those of a repository the merged list says isn't applied yet."""
    if outputs.found is None:
        return []
    told = {item["repository"] for item in merged.unknown if item["message"] == NOT_YET}
    try:
        covered = {
            component.key
            for repository in listing.of(copies)
            if repository.key in told
            for component in repository.components
        }
    except Stop:
        covered = set()
    return sorted(_enabled(copies) - applied.registered(outputs.found) - covered)
