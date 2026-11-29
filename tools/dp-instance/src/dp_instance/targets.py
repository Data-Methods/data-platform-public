"""Which release an instance is on, and whether it may take a target, from its records.

Each Component Repository records the template commit it holds and the Platform Version its
upgrade named. On `stable`, the instance runs the newest published release whose manifest names
the recorded commit of every repository it lists. So a repository a release leaves unchanged
still counts as on that release, and a hand-edited version never counts. A recorded version is
checked against its manifest, and then only later manifests are read; otherwise every published
manifest is matched.

A repository on `canary` runs a candidate's unpublished commits, and takes the candidate's
release once it is published. Versions compare whole, so 2026.3.1 is newer than 2026.3.

A release at an older contract number is one this dp-instance upgrades from and never targets:
`prepare --to` moves the instance off it, and every command that would run its code refuses,
naming the newest published dp-instance that runs it (`older`). A release whose oldest
dp-instance is newer than this one is refused too, naming that version (`refuse_below`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import installed
from . import record as records
from .instance import Instance, SourceRecord
from .manifest import (
    Manifest,
    Releases,
    family,
    minimum_of,
    parse,
    published,
    read_file,
    reader,
    version_key,
)
from .outcome import Stop, failed

# The stop reasons for a release this dp-instance upgrades from, and for one that needs a newer
# dp-instance.
OLDER_RELEASE = "older-release"
BELOW_MINIMUM = "below-minimum"


def matches(document: dict, recorded: dict[str, SourceRecord]) -> bool:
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


def _holds(releases: Releases, version: str, recorded: dict[str, SourceRecord]) -> bool:
    """Whether a published version's manifest names the recorded commit of each repository it lists.

    The raw JSON is matched, as with every published manifest; a tag that moved stops.
    """
    try:
        document = json.loads(releases.text(version))
    except ValueError:
        return False
    return isinstance(document, dict) and matches(document, recorded)


def release_of(recorded: dict[str, SourceRecord], releases: Releases) -> str | None:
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
    """A release as every command names it: its Platform Version and, for a candidate, which."""

    version: str
    # A candidate's number, or empty for one nothing names; None once published.
    candidate: str | None = None


def listed(items: Sequence[str]) -> str:
    """Items as a sentence lists them: `40`, `40 and 42`, `40, 41 and 42`."""
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


def named(*found: Release) -> str:
    """Releases as every command names them: `Platform 2026.9.0`, for a candidate `Platform 2026.9.0,
    candidate 40`, and for two of one version `Platform 2026.9.0, candidate 40 and 42`."""
    said = []
    for version in sorted({item.version for item in found}, key=version_key):
        candidates = {item.candidate for item in found if item.version == version}
        numbers = sorted((item for item in candidates if item), key=int)
        words = [f"candidate {numbers[0]}", *numbers[1:]] if numbers else []
        words += [UNNUMBERED] if "" in candidates else []
        said += [f"{version}, {listed(words)}"] if words else []
        said += [version] if None in candidates else []
    return f"Platform {listed(said)}"


@dataclass(frozen=True)
class Current:
    """What the instance's records say it runs: the published release, or, on candidate
    commits, the canary repositories and the candidate's version, when one is known."""

    version: str | None
    canary: tuple[str, ...]
    candidate: str | None = None
    # The records it was read from, and the Candidate Manifest whose sources they name.
    recorded: dict[str, SourceRecord] = field(default_factory=dict, compare=False)
    manifest: Manifest | None = field(default=None, compare=False)

    @property
    def release(self) -> Release | None:
        """The release, when one is known."""
        if self.version:
            return Release(self.version)
        if self.manifest is not None:
            return release_named(self.manifest)
        return Release(self.candidate, "") if self.candidate else None


def saved_candidates(instance: Instance) -> list[Manifest]:
    """The manifests this workstation's completed runs ran, newest first (`saved`)."""
    return saved(instance.state)


def saved(state: Path) -> list[Manifest]:
    """The manifests the completed runs in a `.dp-instance/` ran, newest first, each named by
    where its run took it from, so a candidate keeps its file's name.

    A run that was refused, failed or replaced never counts, even when the records match its
    manifest, as they would one that names a repository only just set up.
    """
    found = []
    for run in records.records(state):
        if run.status == "complete" and run.manifest_path.is_file():
            try:
                text = run.manifest_path.read_text(encoding="utf-8")
                origin = run.data.get("manifest_origin") or str(run.manifest_path)
                found.append(parse(text, str(origin)))
            except (OSError, Stop):
                continue
    return found


def candidate_number(manifest: Manifest) -> str | None:
    """A candidate's number, from its Candidate Manifest's file name, `candidate-22.json`."""
    number = re.fullmatch(r"candidate-(\d+)\.json", Path(manifest.origin).name)
    return number.group(1) if number else None


def candidate_name(manifest: Manifest) -> str | None:
    """A candidate's manifest file's name, `candidate-22.json`, which the change keeps so every
    workstation names the candidate; None when it has no number."""
    number = candidate_number(manifest)
    return f"candidate-{number}.json" if number else None


def release_named(manifest: Manifest) -> Release:
    """The release a manifest names."""
    if published(manifest.origin):
        return Release(manifest.platform_version)
    return Release(manifest.platform_version, candidate_number(manifest) or "")


def title(manifest: Manifest) -> str:
    """The release a manifest names, as every command names it."""
    return named(release_named(manifest))


def label(manifest: Manifest) -> str:
    """A release as a run's folder names it: `2026.9.0`, or for a candidate
    `2026.9.0-candidate-22`."""
    if published(manifest.origin):
        return manifest.platform_version
    number = candidate_number(manifest)
    return f"{manifest.platform_version}-candidate" + (f"-{number}" if number else "")


def candidate(
    instance: Instance, recorded: dict[str, SourceRecord], given: tuple[Manifest, ...] = ()
) -> Manifest | None:
    """The newest manifest this workstation's completed runs ran, or else of ``given``, whose
    sources the records name."""
    return next(
        (
            found
            for found in (*saved_candidates(instance), *given)
            if matches({"sources": found.sources}, recorded)
        ),
        None,
    )


def candidate_version(
    instance: Instance,
    releases: Releases,
    recorded: dict[str, SourceRecord],
    found: Manifest | None,
    *,
    verified: bool = False,
) -> str | None:
    """The Platform Version of the candidate the records hold, or None if nothing names one.

    ``found``, the Candidate Manifest whose sources are the recorded commits, names it. Otherwise
    it is the newest version the canary records name: once published, only if its manifest names
    their commits; unpublished, unless ``verified`` asks for a checked version or a run here ran
    a manifest of it that names other commits.
    """
    if found is not None:
        return found.platform_version
    named = [
        item.platform_version
        for item in recorded.values()
        if item.channel != "stable" and item.platform_version
    ]
    if not named:
        return None
    newest = max(named, key=version_key)
    if newest in releases.published():
        return newest if _holds(releases, newest, recorded) else None
    if verified or any(item.platform_version == newest for item in saved_candidates(instance)):
        return None
    return newest


def standing(
    instance: Instance,
    releases: Releases,
    recorded: dict[str, SourceRecord],
    *,
    given: tuple[Manifest, ...] = (),
    verified: bool = False,
) -> Current:
    """Where the records say the instance stands: the published release, when every record is
    on `stable`, or else the candidate's version."""
    canary = tuple(sorted(key for key, value in recorded.items() if value.channel != "stable"))
    if not canary:
        return Current(release_of(recorded, releases) if recorded else None, (), recorded=recorded)
    found = candidate(instance, recorded, given)
    return Current(
        None,
        canary,
        candidate_version(instance, releases, recorded, found, verified=verified),
        recorded=recorded,
        manifest=found,
    )


def mixed(recorded: dict[str, SourceRecord]) -> str:
    """Each repository's record, for a stop that names them."""
    return "; ".join(f"{key} records {value.describe()}" for key, value in sorted(recorded.items()))


def manifest_of(
    instance: Instance,
    releases: Releases,
    recorded: dict[str, SourceRecord],
    *,
    given: tuple[Manifest, ...] = (),
) -> Manifest:
    """The manifest of the release the records hold, which a walk runs in its order.

    That is the published release every repository records, or else a Candidate Manifest from
    this workstation's runs or ``given`` whose sources they name. Records that match neither
    stop, naming each repository's.
    """
    version = release_of(recorded, releases) if recorded else None
    if version is not None:
        return releases.manifest(version)
    found = candidate(instance, recorded, given)
    if found is not None:
        return found
    raise Stop(
        "failed",
        "The repositories' records match no published release and no candidate this workstation "
        f"ran: {mixed(recorded)}. Nothing has changed. `dp-instance prepare --candidate <file>`, with the "
        "file of the candidate main is on, names it here. A change may be partly merged: `dp-instance "
        "status` shows it. `dp-instance prepare --update-open` opens an upgrade's missing pull "
        "request.",
        reason="mixed",
    )


def candidate_said(manifest: Manifest) -> str:
    """The sentence naming the dp-instance a candidate at an older contract number names; empty
    when it names none."""
    if manifest.older_tool is None:
        return ""
    return f" Its dp-instance runs it: install it with `{manifest.older_tool}`."


def upgrade_said(releases: Releases, version: str) -> str:
    """The sentence naming how to take a published release: with the dp-instance its release
    names first when this one can't read its manifest, or is older than its minimum, and with
    the newest that runs it for one this dp-instance upgrades from."""
    upgrade = f"`dp-instance prepare --to {version}`"
    document = releases.document(version)
    if releases.unread(version) or installed.below(minimum_of(document)):
        return f" Run `{reader(document, f'platform-release/{version}')}`, then {upgrade}."
    if releases.older(version):
        runner = releases.runner(version)
        if runner is None:
            return f" With the dp-instance that runs it, run {upgrade}."
        return f" Run `dp-instance self update --to {runner}`, then {upgrade}."
    return f" Run {upgrade}."


def next_release(releases: Releases, version: str) -> str | None:
    """The release an instance on ``version`` upgrades to next: the newest release of the next
    Platform Version, which holds its own version's fixes, or else a newer fix of its own."""
    later = [item for item in releases.families() if item > family(version)]
    if later:
        return releases.latest_of(later[0])
    newer = releases.latest_of(family(version))
    return newer if newer is not None and version_key(newer) > version_key(version) else None


def upgrades(releases: Releases, found: Current) -> tuple[list[tuple[str, str]], list[str]]:
    """The published releases an instance may upgrade to, as `check_next_stop` allows them.

    The latest of the next Platform Version and the newest fix of its own come first, each
    labelled, then any other, newest first. A candidate may take its own release once published.
    A release this dp-instance upgrades from is never one: the newest dp-instance that runs it
    takes it.
    """
    start = found.version or found.candidate
    if start is None:
        return [], []
    own = family(start)
    later = [item for item in releases.families() if item > own]
    allowed = [
        version
        for version in releases.published()
        if (family(version) == own or (later and family(version) == later[0]))
        and (
            version_key(version) > version_key(start)
            or (found.version is None and version_key(version) == version_key(start))
        )
        and not releases.older(version)
    ]
    first: list[tuple[str, str]] = []
    following = releases.latest_of(later[0]) if later else None
    if following is not None and following in allowed:
        first.append((following, "latest next Platform Version"))
    newest = releases.latest_of(own)
    if newest is not None and newest in allowed:
        first.append((newest, "newest fix"))
    named = {version for version, _ in first}
    return first, [version for version in reversed(allowed) if version not in named]


def current_version(found: Current, releases: Releases) -> str:
    """The Platform Version the records hold, as `status --json` gives it."""
    if found.version:
        return found.version
    if not found.canary:
        return "no published release"
    if found.candidate is None:
        return "unknown: the commits match no candidate this workstation upgraded to"
    state = "candidate" if found.candidate in releases.published() else "candidate, not published"
    return f"{found.candidate} ({state})"


def check_next_stop(found: Current, releases: Releases, target: Manifest) -> None:
    """Refuse a target that skips a Platform Version, goes back, or is the release already run.

    Every Platform Version is a required stop: an instance moves only to a newer release of its
    own family or of the next; on candidate commits, also to their own release once published.
    On candidate commits, its own version is the one they are a checked candidate of.
    """
    start = found.version or found.candidate
    if found.version is None and not found.canary:
        raise failed(
            "This instance's recorded template commits match no published release, so dp-instance "
            f"can't tell whether it may take Platform {target.platform_version}."
        )
    if start is None:
        # No manifest names these candidate commits, so the newest version their records name is
        # the only guard against going back.
        named = [item.platform_version for item in found.recorded.values() if item.platform_version]
        if not named:
            raise failed(
                "This instance's canary candidate commits name no Platform Version, so dp-instance can't "
                f"tell whether Platform {target.platform_version} would take it back."
            )
        newest = max(named, key=version_key)
        if version_key(target.platform_version) < version_key(newest):
            raise failed(
                f"This instance runs canary candidate commits of Platform {newest} or later; it can't go "
                f"back to {target.platform_version}."
            )
        return
    runs = f"Platform {start}" if found.version else f"canary candidate commits of Platform {start}"
    if found.version is not None and target.platform_version == start:
        raise failed(f"This instance runs {runs} already; nothing to prepare.")
    if version_key(target.platform_version) < version_key(start):
        raise failed(f"This instance runs {runs}; it can't go back to {target.platform_version}.")
    # A candidate's Platform Version may not be published yet.
    families = sorted({*releases.families(), family(start), family(target.platform_version)})
    distance = families.index(family(target.platform_version)) - families.index(family(start))
    if distance > 1:
        stop = releases.latest_of(families[families.index(family(start)) + 1])
        # A family between the start's and the target's is a published one.
        assert stop is not None
        raise failed(
            f"This instance runs {runs}. Every Platform Version is a required stop, "
            f"so it upgrades to {stop} before {target.platform_version}."
            + upgrade_said(releases, stop)
        )


def _release(manifest: Manifest) -> str:
    return (
        f"{'' if published(manifest.origin) else 'candidate '}Platform {manifest.platform_version}"
    )


def older(manifest: Manifest, releases: Releases) -> Stop:
    """The refusal of a command that would run code at an older contract number.

    The release is the one `main` records. The refusal names the newest published dp-instance
    that runs it and the upgrade to the next required stop; on a candidate, the next candidate
    and the candidate's own dp-instance.
    """
    if not published(manifest.origin):
        return Stop(
            "failed",
            f"{_release(manifest)}, which main records, speaks contract number "
            f"{manifest.interface}: this dp-instance upgrades it and doesn't run it; nothing has "
            "changed. Prepare the next candidate with `dp-instance prepare --candidate <file>`."
            + candidate_said(manifest),
            reason=OLDER_RELEASE,
        )
    runner = releases.runner(manifest.platform_version)
    upcoming = next_release(releases, manifest.platform_version)
    upgrade = f"`dp-instance prepare --to {upcoming}`" if upcoming is not None else None
    if runner and upgrade:
        said = f" Run `dp-instance self update --to {runner}`, or upgrade with {upgrade}."
    else:
        said = f" Upgrade with {upgrade}." if upgrade else ""
    return Stop(
        "failed",
        f"{installed.shown(installed.version())} doesn't run Platform {manifest.platform_version}."
        f"{said} Nothing has changed.",
        reason=OLDER_RELEASE,
    )


def refuse_older(manifest: Manifest, releases: Releases) -> None:
    """Refuse to run the code of a release this dp-instance upgrades from."""
    if manifest.older:
        raise older(manifest, releases)


def refuse_below(manifest: Manifest) -> None:
    """Refuse to run a release whose oldest dp-instance is newer than this one."""
    if installed.below(manifest.minimum):
        raise needs(manifest.platform_version, manifest.minimum)


def needs(version: str, minimum: str | None) -> Stop:
    """The refusal of a release whose oldest dp-instance is newer than this one."""
    return Stop(
        "failed",
        f"Platform {version} needs dp-instance {minimum}. Run `dp-instance self update --to "
        f"{minimum}`, then this command again. Nothing has changed.",
        reason=BELOW_MINIMUM,
    )


def target(releases: Releases, version: str | None, file: str | None) -> tuple[Manifest, str]:
    """A prepared upgrade's target and its channel: a published Platform Version on `stable`, or
    a Candidate Manifest on `canary`.

    A release at an older contract number, such as a fix release of an older Platform Version,
    is refused before anything of it is fetched, naming the newest dp-instance that runs it.
    """
    if file is not None:
        found, channel = read_file(Path(file)), "canary"
    else:
        # A target names a version or a file. Its minimum is read before the rest, so a release
        # this dp-instance can't parse still names the dp-instance that runs it.
        assert version is not None
        document = releases.document(version)
        if installed.below(minimum_of(document)):
            raise needs(version, minimum_of(document))
        found, channel = releases.manifest(version), "stable"
    option = f"--candidate {file}" if file is not None else f"--to {version}"
    if found.older:
        runner = releases.runner(found.platform_version) if channel == "stable" else None
        if runner:
            with_it = f" Run `dp-instance self update --to {runner}`, then"
        elif found.older_tool:
            with_it = f"{candidate_said(found)} With it, run"
        else:
            with_it = " With the dp-instance that runs it, run"
        raise Stop(
            "failed",
            f"{_release(found)} speaks contract number {found.interface}: this dp-instance upgrades from it "
            f"and doesn't prepare it; nothing has changed.{with_it} `dp-instance prepare {option}`.",
            reason=OLDER_RELEASE,
        )
    return found, channel
