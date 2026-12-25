"""Where an instance's `main` stands, as every command names it, and whether it may take a target.

`main` stands at the Platform Version its repositories' records name (`active.standing`). Records
naming two are an upgrade merged in part, which a walk never runs. A target is a published
Platform Version on `stable`, or a Release Manifest file on `canary`; one that skips a Platform
Version, goes back, or names a newer dp-instance than this one is refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from . import active, installed
from .active import Held, Standing
from .manifest import (
    VERSION,
    Entry,
    Manifest,
    Releases,
    built,
    family,
    read_file,
    reader,
    sources_said,
    version_key,
)
from .outcome import Stop, failed

# The stop reason for a release that needs a newer dp-instance.
BELOW_MINIMUM = "below-minimum"
# What joins where an instance stands to where an upgrade takes it.
UPGRADING = ", upgrading to "
# `--to main`: each template at its Development Repository's `main`.
MAIN = "main"


def named(standing: Standing) -> str:
    """Where an instance stands, as every header names it: `Platform 2026.11.0`, `Platform
    2026.11.0-rc.3, published as 2026.11.0` or `Platform 2026.10.0, upgrading to 2026.11.0`."""
    said = f"Platform {standing.at}"
    if standing.published_as is not None:
        said += f", published as {standing.published_as}"
    if standing.going is not None:
        said += f"{UPGRADING}{standing.going}"
    return said


def title(manifest: Manifest) -> str:
    """The release a run runs, as a sentence names it, with each template it takes at a source:
    `Platform 2026.11.0, data-platform-iot at 1a2b3c4`."""
    said = release(manifest)
    return f"{said}, {' and '.join(sources(manifest))}" if manifest.sources else said


def release(manifest: Manifest) -> str:
    """The release a run runs, as a header names it above its sources: `Platform 2026.11.0`."""
    return f"Platform {manifest.platform_version}"


def sources(manifest: Manifest) -> list[str]:
    """Each template the release takes at a source, as a header lists them: `data-platform-iot
    at 1a2b3c4`."""
    return sources_said(manifest.sources)


def said(sentence: str, manifest: Manifest, then: str = "") -> str:
    """``sentence``, which names the release, with a full stop, or with a colon and the templates
    it takes at a source a line each below it, then ``then``, any sentences that follow."""
    listed = sources(manifest)
    if not listed:
        return f"{sentence}. {then}" if then else f"{sentence}."
    lines = [f"{sentence}, with:", *(f"- {item}" for item in listed)]
    return "\n".join([*lines, then] if then else lines)


def label(manifest: Manifest) -> str:
    """A release as a run's folder names it: `2026.11.0`, `2026.11.0-rc.3`, or with sources taken
    on it `2026.11.0-source`."""
    return manifest.platform_version + ("-source" if manifest.sources else "")


def mixed(held: Mapping[str, Held]) -> str:
    """Each repository's record, for a stop that names them."""
    return "; ".join(
        f"{key} records {item.repo} commit {item.commit[:12]}"
        + (f", Platform {item.platform_version}" if item.platform_version else "")
        for key, item in sorted(held.items())
    )


def part_merged(held: Mapping[str, Held]) -> Stop:
    """The stop for records naming more than one Platform Version, as an upgrade merged in part
    leaves."""
    return Stop(
        "failed",
        f"main's records name no one Platform Version: {mixed(held)}. A Platform Upgrade may be "
        "merged in part: merge its remaining pull requests (`dp-instance status` lists them), or "
        "run its `dp-instance prepare … --open-prs` again. Nothing has changed.",
        reason="mixed",
    )


def unnamed(held: Mapping[str, Held]) -> Stop:
    """The stop for records that name no Platform Version, as a repository's `repo init` from a
    development commit leaves."""
    return Stop(
        "failed",
        f"main's records name no Platform Version: {mixed(held)}. `dp-instance prepare --to "
        "<version> --open-prs` puts the instance on a release. Nothing has changed.",
        reason="unnamed",
    )


def on_main(held: Mapping[str, Held], releases: Releases) -> tuple[Manifest, Standing]:
    """The release `main` is on, which a walk runs, and where it stands; records naming no one
    Platform Version stop."""
    standing = active.standing(held.values(), releases)
    if standing.at is None:
        raise unnamed(held)
    if standing.going is not None:
        raise part_merged(held)
    return active.manifest(held, standing.at), standing


def _dp_instance(document: dict) -> str | None:
    """The dp-instance version a published manifest names."""
    named = document.get("dp_instance")
    version = named.get("version") if isinstance(named, dict) else None
    return version if isinstance(version, str) and installed.VERSION.fullmatch(version) else None


def needs(to: str, version: str | None, minimum: str | None) -> Stop:
    """The refusal of a release whose dp-instance is newer than this one; ``to`` is how `self
    update --to` names it."""
    return Stop(
        "failed",
        f"Platform {version} needs dp-instance {minimum} or later; this is "
        f"{installed.version()}. Run `dp-instance self update --to {to}`. Nothing has changed.",
        reason=BELOW_MINIMUM,
    )


def refuse_older(releases: Releases, standing: Standing) -> None:
    """Refuse to run the release `main` is on when the dp-instance its published manifest names
    is newer than this one; an unpublished candidate names none to check."""
    version = standing.published_as or standing.at
    if version is None or version not in releases.published():
        return
    wanted = _dp_instance(releases.document(version))
    if installed.below(wanted):
        raise needs(version, version, wanted)


def upgrade_said(releases: Releases, version: str) -> str:
    """The sentence naming how to take a published release: with the dp-instance its release
    names first when this one can't read its manifest, or is older than it."""
    upgrade = f"`dp-instance prepare --to {version} --open-prs`"
    document = releases.document(version)
    if releases.unread(version) or installed.below(_dp_instance(document)):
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


def on_sources(on: Manifest, sources: Mapping[str, Entry]) -> Manifest:
    """The release `main` is on, ``on``, with each template of ``sources`` at its source."""
    return built(on.platform_version, on.dp_instance, {**on.templates, **sources}, on.origin)


def at_main(templates: Iterable[str]) -> dict[str, str]:
    """What `--to main` names: every template at its Development Repository's `main`, as one
    `--source <template>=main` each."""
    return {template: MAIN for template in sorted(templates)}


def is_version(to: str) -> bool:
    """Whether a `--to` names a Platform Version, not a manifest file."""
    return VERSION.fullmatch(to) is not None and not Path(to).is_file()


def target(releases: Releases, to: str) -> Manifest:
    """A target: a published Platform Version, or a Release Manifest file.

    The dp-instance a target names is read before the rest, so one this dp-instance
    can't parse still names the dp-instance that runs it; a newer one stops.
    """
    if not is_version(to):
        found = read_file(Path(to))
        wanted = found.dp_instance.version if found.dp_instance is not None else None
        if installed.below(wanted):
            raise needs(to, found.platform_version, wanted)
        return found
    wanted = _dp_instance(releases.document(to))
    if installed.below(wanted):
        raise needs(to, to, wanted)
    return releases.manifest(to)


def start(standing: Standing, target: Manifest | None, held: Mapping[str, Held]) -> str:
    """Where a build of ``target`` starts: where `main` stands, or, for an upgrade merged in part
    that the target finishes, the older Platform Version; records naming no one Platform Version
    stop."""
    if standing.at is None:
        raise unnamed(held)
    if standing.going is None:
        return standing.at
    if target is not None and target.platform_version == standing.going:
        return standing.at
    raise part_merged(held)
