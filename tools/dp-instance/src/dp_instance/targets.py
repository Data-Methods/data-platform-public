"""Which release an instance's `main` is on, from its records, and whether it may take a target.

Each Component Repository records the template commit it holds and the Platform Version its
upgrade named. `main` is on the newest published release whose manifest names the recorded
commit of every repository. A recorded version is checked against its manifest, and then only
later manifests are read; otherwise every published manifest is matched. So a repository a
release leaves unchanged still counts as on that release, and a hand-edited version never counts.

A record no published release holds, on the development instance, is matched against the
manifests the shared state stores (`on_main`): a candidate's, or a release's with templates at
their sources' commits. Records that match no stored manifest whole are composed from one, or
from a published release, with each other template at a commit a stored source named. Records
each held by a published release but by no one release are an upgrade merged in part, and match
nothing: that is never composed. Versions compare whole, so 2026.3.1 is newer than 2026.3.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import installed
from .instance import SourceRecord
from .manifest import (
    VERSION,
    Manifest,
    Releases,
    Repository,
    family,
    minimum_of,
    parse,
    published,
    read_file,
    reader,
    sourced,
    sources_said,
    version_key,
)
from .outcome import Stop, failed
from .shared import Stored

# The stop reason for a release that needs a newer dp-instance.
BELOW_MINIMUM = "below-minimum"


def matches(document: dict, recorded: Mapping[str, SourceRecord]) -> bool:
    """Whether the manifest lists at least one mapped repository, and each it lists records its
    commit."""
    sources = document.get("sources")
    if not isinstance(sources, dict):
        return False
    listed = [template for template in sources if template in recorded]
    if not listed:
        return False
    for template in listed:
        if recorded[template].commit != sources[template]:
            return False
    return True


def _holds(releases: Releases, version: str, recorded: Mapping[str, SourceRecord]) -> bool:
    """Whether a published version's manifest names the recorded commit of each repository it lists.

    The raw JSON is matched, as with every published manifest; a tag that moved stops.
    """
    try:
        document = json.loads(releases.text(version))
    except ValueError:
        return False
    return isinstance(document, dict) and matches(document, recorded)


def release_of(recorded: Mapping[str, SourceRecord], releases: Releases) -> str | None:
    """The newest published release whose manifest names the recorded commit of every repository
    it lists, or None.

    When the newest version a stable record names holds, only later manifests are read.
    """
    named = [
        item.platform_version
        for item in recorded.values()
        if item.channel == "stable" and item.platform_version
    ]
    published = releases.published()
    newest = max(named, key=version_key) if named else None
    if newest in published and _holds(releases, newest, recorded):
        later = [version for version in published if version_key(version) > version_key(newest)]
        return next(
            (version for version in reversed(later) if _holds(releases, version, recorded)), newest
        )
    return next(
        (version for version, document in releases.documents() if matches(document, recorded)), None
    )


# How a candidate whose number nothing names is said.
UNNUMBERED = "a candidate"


@dataclass(frozen=True)
class Release:
    """A release as every command names it: its Platform Version and, for a candidate, which, or
    the sources taken on it."""

    version: str
    # A candidate's number, or empty for one nothing names; None once published.
    candidate: str | None = None
    # The sources taken on the release, as their manifest's origin names them.
    sources: str = ""


def _order(release: Release) -> tuple:
    """Where a release sorts: by version, its candidates by number, then its sources, then the
    release itself."""
    if release.candidate is None:
        return version_key(release.version), 2, 0, ""
    if release.candidate:
        return version_key(release.version), 0, int(release.candidate), ""
    return version_key(release.version), 1, 0, release.sources


def _words(release: Release) -> str:
    """A release without `Platform`: `2026.9.0`, `2026.9.0, candidate 40`, `2026.9.0, a
    candidate` or `2026.9.0, data-platform-infrastructure at 1a2b3c4`."""
    if release.candidate is None:
        return release.version
    which = f"candidate {release.candidate}" if release.candidate else release.sources or UNNUMBERED
    return f"{release.version}, {which}"


# What joins where an instance stands to where an upgrade takes it.
UPGRADING = ", upgrading to "


def named(*found: Release) -> str:
    """Releases as every command names them: `Platform 2026.9.0`, for a candidate `Platform
    2026.9.0, candidate 40`, and for components at more than one, the oldest as where the instance
    stands and the newest as where it is going, `Platform 2026.8.0, upgrading to 2026.9.0`."""
    ordered = sorted(set(found), key=_order)
    said = _words(ordered[0])
    if len(ordered) > 1:
        said += f"{UPGRADING}{_words(ordered[-1])}"
    return f"Platform {said}"


def candidate_number(manifest: Manifest) -> str | None:
    """A candidate's number, from its Candidate Manifest's file name, `candidate-22.json`."""
    number = re.fullmatch(r"candidate-(\d+)\.json", Path(manifest.origin).name)
    return number.group(1) if number else None


def release_named(manifest: Manifest) -> Release:
    """The release a manifest names."""
    if published(manifest.origin):
        return Release(manifest.platform_version)
    if sourced(manifest.origin):
        return Release(manifest.platform_version, "", manifest.origin)
    return Release(manifest.platform_version, candidate_number(manifest) or "")


def title(manifest: Manifest) -> str:
    """The release a manifest names, as every command names it."""
    return named(release_named(manifest))


def label(manifest: Manifest) -> str:
    """A release as a run's folder names it: `2026.9.0`, for a candidate
    `2026.9.0-candidate-22`, or with sources taken on it `2026.9.0-source`."""
    if published(manifest.origin):
        return manifest.platform_version
    if sourced(manifest.origin):
        return f"{manifest.platform_version}-source"
    number = candidate_number(manifest)
    return f"{manifest.platform_version}-candidate" + (f"-{number}" if number else "")


# The manifest `main` is on -----------------------------------------------------------------


def _first(manifest: Manifest) -> tuple:
    """Where a candidate sorts: by its Platform Version, then its number, one without a number
    after those with one."""
    number = candidate_number(manifest)
    return version_key(manifest.platform_version), number is None, int(number or 0)


def _newest(recorded: Mapping[str, SourceRecord]) -> str | None:
    """The newest Platform Version the records name, or None when they name none."""
    named = [item.platform_version for item in recorded.values() if item.platform_version]
    return max(named, key=version_key) if named else None


def _bases(
    releases: Releases, entries: Sequence[Stored], version: str | None
) -> list[tuple[Manifest, Stored | None]]:
    """What a manifest `main` is on may be composed from, each with its stored entry, None for a
    published release. With ``version``, the newest Platform Version the records name, only
    manifests of it, each published release first; otherwise each stored candidate, newest first,
    then each published release this dp-instance reads, newest first. A stored manifest built
    from sources is a source's, never a base."""
    stored = [
        (entry.manifest, entry)
        for entry in reversed(entries)
        if not entry.refs and not sourced(entry.manifest.origin)
    ]
    released: list[tuple[Manifest, Stored | None]] = []
    for name in reversed(releases.published()):
        if releases.unread(name) is not None or version not in (None, name):
            continue
        try:
            released.append((releases.manifest(name), None))
        except Stop:
            continue
    if version is None:
        return [*stored, *released]
    return [*released, *(item for item in stored if item[0].platform_version == version)]


def _named(entries: Sequence[Stored]) -> dict[tuple[str, str], Stored]:
    """Each template and commit a stored source names, by its refs or its name, with the newest
    entry that names it: an entry names every source its target carried."""
    return {
        (template, entry.manifest.sources[template]): entry
        for entry in entries
        for template in (*entry.refs, *sourced(entry.manifest.origin))
        if template in entry.manifest.sources
    }


@dataclass(frozen=True)
class Resolved:
    """The manifest `main` is on, the release or candidate it is built on, None when that isn't
    stored, and each stored entry it is read from, which the shared state keeps while `main` is
    on it."""

    manifest: Manifest
    base: Manifest | None
    through: tuple[Stored, ...]


def _composed(
    releases: Releases,
    commits: Mapping[str, str],
    entries: Sequence[Stored],
    version: str | None,
) -> Resolved | None:
    """The first base whose every template that differs from ``commits`` a stored source names at
    that commit, with those templates at their commits. None when no base passes."""
    named = _named(entries)
    for base, stored in _bases(releases, entries, version):
        differing = [
            template for template, commit in commits.items() if base.sources.get(template) != commit
        ]
        if not all((template, commits[template]) in named for template in differing):
            continue
        joined = [
            repository
            for template in differing
            if base.repository(template) is None
            and (repository := named[(template, commits[template])].manifest.repository(template))
            is not None
        ]
        built = with_sources(base, {key: commits[key] for key in differing}, differing, joined)
        through = [named[(template, commits[template])] for template in differing]
        if stored is not None:
            through.append(stored)
        return Resolved(built, base, tuple({id(item): item for item in through}.values()))
    return None


def resolve(
    releases: Releases,
    recorded: Mapping[str, SourceRecord],
    stored: Callable[[], list[Stored]],
) -> Resolved | None:
    """The manifest `main` is on, from its records: the published release that holds every
    recorded commit, or a stored manifest whose sources are the records, or one composed from a
    base and stored sources (`_composed`). None when nothing matches, as when an upgrade is merged
    in part.

    ``stored`` reads the shared state's manifests, and is called only when a recorded commit is
    in no published release, which on a client's instance it never is.
    """
    if not recorded:
        return None
    version = release_of(recorded, releases)
    if version is not None and not leaves_out(releases.document(version).get("sources"), recorded):
        found = releases.manifest(version)
        return Resolved(found, found, ())
    commits = {template: item.commit for template, item in recorded.items()}
    if all(releases.released(template, commit) for template, commit in commits.items()):
        # A release that leaves a mapped template out is said by the apply that refuses it.
        if version is None:
            return None
        found = releases.manifest(version)
        return Resolved(found, found, ())
    entries = stored()
    newest = _newest(recorded)
    composed = _composed(releases, commits, entries, newest)
    exact = [entry for entry in entries if entry.manifest.sources == commits]
    if exact:
        entry = min(exact, key=lambda item: _first(item.manifest))
        if not entry.refs and not sourced(entry.manifest.origin):
            return Resolved(entry.manifest, entry.manifest, (entry,))
        # A source's base is the release it was taken on, never a manifest built from sources.
        return Resolved(entry.manifest, composed.base if composed else None, (entry,))
    return composed


def on_main(
    releases: Releases,
    recorded: Mapping[str, SourceRecord],
    stored: Callable[[], list[Stored]],
) -> Manifest | None:
    """The manifest `main` is on (`resolve`)."""
    found = resolve(releases, recorded, stored)
    return found.manifest if found is not None else None


def leaves_out(sources: object, recorded: Mapping[str, SourceRecord]) -> bool:
    """Whether a manifest's sources leave out a repository the records are of."""
    return not isinstance(sources, dict) or not recorded.keys() <= sources.keys()


def mixed(recorded: Mapping[str, SourceRecord]) -> str:
    """Each repository's record, for a stop that names them."""
    return "; ".join(f"{key} records {value.describe()}" for key, value in sorted(recorded.items()))


def part_merged(recorded: Mapping[str, SourceRecord]) -> Stop:
    """The stop for records that match no one release, as an upgrade merged in part leaves."""
    return Stop(
        "failed",
        f"main's records match no one release: {mixed(recorded)}. A Platform Upgrade may be merged "
        "in part: merge its remaining pull requests (`dp-instance status` lists them), or run its "
        "`dp-instance prepare … --open-prs` again. Nothing has changed.",
        reason="mixed",
    )


def manifest_of(
    releases: Releases,
    recorded: Mapping[str, SourceRecord],
    stored: Callable[[], list[Stored]],
) -> Manifest:
    """The manifest `main` is on, which a walk runs in its order; records that match none stop."""
    found = on_main(releases, recorded, stored)
    if found is None:
        raise part_merged(recorded)
    return found


def upgrade_said(releases: Releases, version: str) -> str:
    """The sentence naming how to take a published release: with the dp-instance its release
    names first when this one can't read its manifest, or is older than its minimum."""
    upgrade = f"`dp-instance prepare --to {version} --open-prs`"
    document = releases.document(version)
    if releases.unread(version) or installed.below(minimum_of(document)):
        return f" Run `{reader(document, f'platform-release/{version}')}`, then {upgrade}."
    return f" Run {upgrade}."


def next_release(releases: Releases, version: str) -> str | None:
    """The release an instance on ``version`` upgrades to next: the newest release of the next
    Platform Version, which holds its own version's fixes, or else a newer fix of its own."""
    later = [item for item in releases.families() if item > family(version)]
    if later:
        return releases.latest_of(later[0])
    newer = releases.latest_of(family(version))
    return newer if newer is not None and version_key(newer) > version_key(version) else None


def check_next_stop(start: str, releases: Releases, target: Manifest) -> None:
    """Refuse a target that skips a Platform Version or goes back from ``start``, the Platform
    Version `main` is on.

    Every Platform Version is a required stop: an instance moves only to a release of its own
    family or of the next.
    """
    if version_key(target.platform_version) < version_key(start):
        raise failed(
            f"This instance runs Platform {start}; it can't go back to {target.platform_version}."
        )
    # A candidate's Platform Version may not be published yet.
    families = sorted({*releases.families(), family(start), family(target.platform_version)})
    distance = families.index(family(target.platform_version)) - families.index(family(start))
    if distance > 1:
        stop = releases.latest_of(families[families.index(family(start)) + 1])
        # A family between the start's and the target's is a published one.
        assert stop is not None
        raise failed(
            f"This instance runs Platform {start}. Every Platform Version is a required stop, "
            f"so it upgrades to {stop} before {target.platform_version}."
            + upgrade_said(releases, stop)
        )


def refuse_below(manifest: Manifest) -> None:
    """Refuse to run a release whose oldest dp-instance is newer than this one."""
    if installed.below(manifest.minimum):
        raise needs(manifest.platform_version, manifest.minimum)


def needs(version: str, minimum: str | None) -> Stop:
    """The refusal of a release whose oldest dp-instance is newer than this one."""
    return Stop(
        "failed",
        f"Platform {version} needs dp-instance {minimum} or later; this is "
        f"{installed.version()}. Run `dp-instance self update --to {version}`. Nothing has changed.",
        reason=BELOW_MINIMUM,
    )


def with_sources(
    base: Manifest,
    sources: Mapping[str, str],
    named: Collection[str],
    joined: Sequence[Repository] = (),
) -> Manifest:
    """``base`` with each template of ``sources`` at that commit, named by the templates of
    ``named``, each at its commit. Each repository of ``joined``, a template ``base`` doesn't
    name, goes last in the order: a plan stops on an output that isn't published earlier."""
    document = json.loads(base.text)
    document["sources"] = {**base.sources, **sources}
    for repository in joined:
        entry = [{"key": item.key, "command": item.command} for item in repository.components]
        document["order"].append({"repository": repository.key, "components": entry})
    text = json.dumps(document, indent=2) + "\n"
    said = {
        template: document["sources"][template]
        for template in named
        if template in document["sources"]
    }
    return parse(text, sources_said(said) if said else base.origin)


def stored_as(releases: Releases, target: Manifest) -> Manifest:
    """``target`` as the shared state stores it: a published release carrying templates it
    doesn't name is named by them, so it reads back as one composed from that release does."""
    if not published(target.origin):
        return target
    named = releases.manifest(target.platform_version).sources
    carried = {key: commit for key, commit in target.sources.items() if key not in named}
    return parse(target.text, sources_said(carried)) if carried else target


def check_sources(on: Manifest, templates: Collection[str]) -> None:
    """Refuse sources of ``templates`` the release `main` is on, ``on``, doesn't include."""
    unnamed = sorted(template for template in templates if template not in on.sources)
    if unnamed:
        raise failed(
            f"{title(on)}, which main is on, doesn't include {', '.join(unnamed)}, which "
            "--source names; nothing has changed."
        )


def on_sources(
    on: Manifest, sources: Mapping[str, str], joining: Repository | None = None
) -> Manifest:
    """The release `main` is on, ``on``, with each template of ``sources`` at its source's
    commit; the sources `main` is on already stay in its name, each at the commit ``on`` holds.
    ``joining`` is the entry of a template ``on`` doesn't name, whose source is among them."""
    joined = [joining] if joining is not None else []
    return with_sources(on, sources, {*sourced(on.origin), *sources}, joined)


def is_version(to: str) -> bool:
    """Whether a `--to` names a Platform Version, not a manifest file."""
    return VERSION.fullmatch(to) is not None and not Path(to).is_file()


def target(releases: Releases, to: str) -> tuple[Manifest, str]:
    """A target and its channel: a published Platform Version on `stable`, or a Release Manifest
    file on `canary`. A published release's oldest dp-instance is read before the rest, so one
    this dp-instance can't parse still names the dp-instance that runs it."""
    if not is_version(to):
        return read_file(Path(to)), "canary"
    document = releases.document(to)
    if installed.below(minimum_of(document)):
        raise needs(to, minimum_of(document))
    return releases.manifest(to), "stable"
