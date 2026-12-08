"""What the platform runs, as every command's header names it, and what `main` holds that it
doesn't, which is merged and not applied.

A component's applied commit, in the Component Outputs, holds the template source record of the
release it was applied from, and `main` holds the commits merged since. Components at different
releases, as while an upgrade is part applied, name the oldest and, as where it is going, the
newest. Nothing here stops a command: what can't be read is said.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from . import applied, gitops, places, targets
from .instance import INFRASTRUCTURE, Instance, SourceRecord, listed_components
from .manifest import Manifest, Releases
from .outcome import Stop
from .screen import grouped
from .shared import Stored
from .targets import Release

NOT_APPLIED = "Platform not applied yet"
UNKNOWN = "Platform unknown"


def reader(
    instance: Instance,
    releases: Releases,
    recorded: Mapping[str, SourceRecord],
    stored: Callable[[], list[Stored]],
) -> Manifest | None:
    """The release whose commands read the Component Outputs: the manifest `main` is on, else, as
    while `main` holds part of an upgrade, the first of the stored manifests and the published
    releases, newest first, that names every mapped repository, or failing that Infrastructure's;
    None when nothing reads them, as when the release `main` is on can't be read."""
    try:
        found = targets.on_main(releases, recorded, stored)
    except Stop:
        return None
    if found is not None:
        return found
    released = all(releases.released(key, item.commit) for key, item in recorded.items())
    known = [] if released else [entry.manifest for entry in reversed(stored())]
    try:
        for version in reversed(releases.published()):
            if releases.unread(version) is None:
                known.append(releases.manifest(version))
    except Stop:
        pass
    wanted = set(instance.components)
    for needed in (wanted, wanted & {INFRASTRUCTURE}):
        for manifest in known:
            if needed and needed <= manifest.sources.keys():
                return manifest
    return None


def said(
    instance: Instance,
    releases: Releases,
    manifest: Manifest | None,
    outputs: applied.Outputs,
    copies: Mapping[str, Path],
    stored: Callable[[], list[Stored]],
) -> str:
    """What the platform runs. ``manifest`` is the release whose commands read the outputs, and
    ``copies`` hold the applied commits."""
    if manifest is None or outputs.found is None:
        return UNKNOWN
    try:
        recorded = _recorded(instance, manifest, outputs.found, copies)
        if recorded is None:
            return UNKNOWN
        if not recorded:
            return NOT_APPLIED
        found = _releases(releases, recorded, stored)
    except Stop:
        return UNKNOWN
    return targets.named(*found) if found else UNKNOWN


def works_on(doing: str, release: str, runs: str) -> str:
    """What a command works on, as its header's last line says it, with the release it goes to
    when the line above doesn't end with it."""
    going = targets.UPGRADING + release.removeprefix("Platform ")
    return doing if runs == release or runs.endswith(going) else f"{doing}, {release}"


@dataclass(frozen=True)
class _Applied:
    """One component's applied commit: its key, its repository's template, when the map holds it,
    its commit, None for one no walk has applied, and whether it could be read."""

    key: str
    template: str | None
    commit: str | None
    read: bool


def _each(instance: Instance, manifest: Manifest, found: dict) -> list[_Applied]:
    """Each component's applied commit; a retired component, which the release doesn't name, has
    none here."""
    commits, _ = applied.applied_commits(found)
    walked = {component.key for repository in manifest.order for component in repository.components}
    each = []
    for item in found.get("components") or []:
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        key = (registration.get("component") or {}).get("key")
        if key in walked:
            template = applied.template_of(instance, registration)
            each.append(_Applied(key, template, commits.get(key), key in commits))
    return each


def _recorded(
    instance: Instance, manifest: Manifest, found: dict, copies: Mapping[str, Path]
) -> set[tuple[str, SourceRecord]] | None:
    """Each applied component's template and the record its applied commit holds; None when one
    can't be read."""
    read: dict[tuple[str, str], SourceRecord | None] = {}
    for item in _each(instance, manifest, found):
        if not item.read:
            return None
        if item.commit is None:
            continue
        if item.template is None or item.template not in copies:
            return None
        at = (item.template, item.commit)
        if at not in read:
            read[at] = SourceRecord.read(copies[item.template], item.commit)
    recorded = {(template, record) for (template, _), record in read.items() if record is not None}
    return None if None in read.values() else recorded


def applied_versions(
    instance: Instance,
    manifest: Manifest,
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
    for item in _each(instance, manifest, found):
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


def _releases(
    releases: Releases,
    recorded: set[tuple[str, SourceRecord]],
    stored: Callable[[], list[Stored]],
) -> set[Release]:
    """The releases the records are from: the one they all name, else the fewest that name each,
    a candidate nothing names by its record's version. Empty when a record names none."""
    each = dict(recorded)
    if len(each) == len(recorded):
        whole = targets.on_main(releases, each, stored)
        if whole is not None:
            return {targets.release_named(whole)}
    unreleased = any(not releases.released(key, item.commit) for key, item in recorded)
    known = [
        *(
            (targets.release_named(entry.manifest), entry.manifest.sources)
            for entry in (stored() if unreleased else [])
        ),
        *(
            (Release(version), document.get("sources"))
            for version, document in releases.documents()
        ),
    ]
    left = set(recorded)
    held_by: set[Release] = set()
    while left:
        # The release that names the most of them, the newest of those that name as many.
        best: Release | None = None
        names: set[tuple[str, SourceRecord]] = set()
        for release, sources in known:
            held = {item for item in left if _names(sources, item)}
            if len(held) > len(names):
                best, names = release, held
        if best is None:
            break
        held_by.add(best)
        left -= names
    for _, record in left:
        if record.channel == "stable" or not record.platform_version:
            return set()
        held_by.add(Release(record.platform_version, ""))
    return held_by


def _names(sources: object, item: tuple[str, SourceRecord]) -> bool:
    template, record = item
    return isinstance(sources, dict) and sources.get(template) == record.commit


# What is merged and not applied ------------------------------------------------------------

MERGED = "Merged, not applied:"
# Why no repository's merged commits are known.
NOT_READ = "the Component Outputs weren't read"
NONE_APPLIED = "nothing is applied yet"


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


def _listed(copies: Mapping[str, Path]) -> frozenset[str]:
    """The components `components.json` lists, the only ones a walk includes; none when it can't
    be read, and then every component counts."""
    try:
        return listed_components(copies)
    except Stop:
        return frozenset()


def merged(
    instance: Instance,
    manifest: Manifest | None,
    outputs: applied.Outputs,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> Merged:
    """What ``mains``, each repository's `main`, hold that the platform hasn't applied; empty, with
    why, when the Component Outputs weren't read or nothing is applied yet, as the header says."""
    if manifest is None or outputs.found is None:
        return Merged(unread=NOT_READ)
    each = _each(instance, manifest, outputs.found)
    if not any(item.commit for item in each):
        return Merged(unread=NONE_APPLIED)
    listed = _listed(copies)
    commits: list[dict[str, str]] = []
    unknown: list[dict[str, str]] = []
    for repository in manifest.order:
        key = repository.key
        # No walk includes a component the list leaves out, so its applied commit stays behind.
        own = [item for item in each if item.template == key and (not listed or item.key in listed)]
        if key not in copies or not (
            own or any(component.key in listed for component in repository.components)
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
        raise Stop("failed", "not applied yet")
    missing = sorted(commit for commit in at if not places.has(copy, commit))
    if missing:
        raise Stop("failed", f"the commit applied, {missing[0][:12]}, isn't in its copy")
    # The oldest commit applied is the one the most commits follow.
    found = max((gitops.first_parents(copy, commit, main) for commit in at), key=len)
    return [{"repository": key, "commit": commit, "subject": said} for commit, said in found]


def left(
    instance: Instance,
    manifest: Manifest | None,
    outputs: applied.Outputs,
    merged: Merged,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> list[str]:
    """Each component an apply that stopped partway left: one behind `main` that the merged list
    doesn't tell of, since that names no commit of its repository, or another of the repository's
    components isn't behind."""
    if manifest is None or outputs.found is None:
        return []
    listed = _listed(copies)
    each = [
        item
        for item in _each(instance, manifest, outputs.found)
        if item.template in mains and (not listed or item.key in listed)
    ]
    current = [item for item in each if item.commit == mains[item.template or ""]]
    told = {item["repository"] for item in (*merged.commits, *merged.unknown)}
    told -= {item.template for item in current}
    return [item.key for item in each if item not in current and item.template not in told]
