"""The active manifest: what each Component Repository's `main` records, and where that stands.

Each repository's template source record names its template's repository, commit and the Platform
Version the upgrade that wrote it named; the Template Version is the stamp beside it, which a
template at a source has none of. Every upgrade rewrites every record, so the records alone say
where the instance stands.

Records written before Platform 2026.11.0 are read with one more rule until every instance is on
it: a release before it left a template it didn't change at its older version, so records naming
a release whose published manifest is at schema 3 count as the newest such release that names
each of their commits.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .instance import TEMPLATE_VERSION, TEMPLATE_VERSION_FILE, SourceRecord, template_version
from .manifest import (
    Entry,
    Manifest,
    Releases,
    base,
    built,
    candidate_number,
    version_key,
)
from .outcome import failed

# Where the active manifest comes from, as a run's record names it.
MAIN = "main"


@dataclass(frozen=True)
class Held:
    """One repository's record and Template Version."""

    template: str
    repo: str
    commit: str
    # None for a template at a source.
    version: str | None
    platform_version: str | None


def _held(record: SourceRecord, version: str | None) -> Held:
    return Held(record.template, record.repository, record.commit, version, record.platform_version)


def on_main(copies: Mapping[str, Path]) -> dict[str, Held]:
    """Each repository's record and Template Version at `main`, as its copy holds it."""
    found = {}
    for key, copy in sorted(copies.items()):
        record = SourceRecord.read(copy)
        if record is None:
            raise failed(f"{key}'s main has no template source record.")
        found[key] = _held(record, template_version(copy))
    return found


def at(copy: Path, commit: str) -> Held | None:
    """A repository's record and Template Version at one of its commits; None without a
    record."""
    record = SourceRecord.read(copy, commit)
    if record is None:
        return None
    stamp = (gitops.show(copy, commit, TEMPLATE_VERSION_FILE.as_posix()) or "").strip()
    return _held(record, stamp if TEMPLATE_VERSION.fullmatch(stamp) else None)


@dataclass(frozen=True)
class Standing:
    """Where an instance stands: the Platform Version its records name, the oldest when they're
    mixed; the newest while an upgrade is merged in part; and the release a candidate's commits
    became, once published."""

    at: str | None
    going: str | None = None
    published_as: str | None = None


def _folded(held: Collection[Held], releases: Releases) -> set[str]:
    """The Platform Versions the records count as; a record naming none is left out."""
    named = [item for item in held if item.platform_version]
    versions = {str(item.platform_version) for item in named}
    if all(candidate_number(version) is not None for version in versions):
        return versions
    published = releases.published()
    older = [
        item
        for item in named
        if item.platform_version in published
        and releases.document(str(item.platform_version)).get("schema_version") == 3
    ]
    if not older:
        return versions
    for version, document in releases.documents():
        sources = document.get("sources")
        if document.get("schema_version") == 3 and isinstance(sources, dict):
            if all(sources.get(item.template) == item.commit for item in older):
                kept = {str(item.platform_version) for item in named if item not in older}
                return {*kept, version}
    return versions


def _published_as(at: str, held: Collection[Held], releases: Releases) -> str | None:
    """The release a candidate's records became, when its published manifest names each of their
    commits."""
    release = base(at)
    if release not in releases.published() or releases.unread(release) is not None:
        return None
    templates = releases.document(release).get("templates")
    if not isinstance(templates, dict):
        return None
    for item in held:
        entry = templates.get(item.template)
        if not isinstance(entry, dict) or entry.get("commit") != item.commit:
            return None
    return release


def standing(held: Collection[Held], releases: Releases) -> Standing:
    """Where the records stand: one Platform Version, or the oldest and the newest of an upgrade
    merged in part."""
    versions = sorted(_folded(held, releases), key=version_key)
    if not versions:
        return Standing(None)
    if len(versions) > 1:
        return Standing(versions[0], versions[-1])
    at = versions[0]
    found = _published_as(at, held, releases) if candidate_number(at) is not None else None
    return Standing(at, None, found)


def manifest(held: Mapping[str, Held], at: str) -> Manifest:
    """The release `main` is on, at ``at``, as a run runs it."""
    templates = {key: Entry(item.repo, item.commit, item.version) for key, item in held.items()}
    return built(at, None, templates, MAIN)
