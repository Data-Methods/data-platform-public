"""Fetch each repository's template source at a target, which prepare upgrades from and preflight
checks against.

A published release's sources come from each template's Release Repository. So does a
candidate's, where a published Release Manifest names its commit; otherwise it comes from the
template's Development Repository, through the development key. Every source is fetched with Git
at once, each into its own folder. Only the target's sources are kept: an earlier target's folder
goes, with its environment.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import gitops, template_access
from .instance import Instance, SourceRecord
from .manifest import Manifest, Releases, version_key
from .outcome import Stop, failed


def from_development(
    releases: Releases, manifest: Manifest, channel: str | None, repository: str
) -> bool:
    """Whether the target's source comes from the template's Development Repository: a
    candidate's commit that no published Release Manifest names."""
    return channel != "stable" and not releases.released(repository, manifest.sources[repository])


def check_development_keys(
    instance: Instance,
    releases: Releases,
    manifest: Manifest,
    channel: str | None,
    repositories: Sequence[str],
) -> None:
    """Stop before anything is fetched when a template's source comes from its Development
    Repository and this workstation has no development key for it, the only way a candidate
    reads it."""
    missing = [
        key
        for key in repositories
        if from_development(releases, manifest, channel, key)
        and not template_access.Access(
            instance.key, key + gitops.DEVELOPMENT_SUFFIX
        ).private.is_file()
    ]
    if not missing:
        return
    raise Stop(
        "failed",
        "A candidate reads each development repository only through its key, and this workstation "
        f"has none for {', '.join(missing)}; nothing has changed. Set each up with "
        + ", ".join(f"`dp-instance template-access setup {key} --development`" for key in missing)
        + ".",
        reason="development-keys",
        missing=missing,
    )


def fetch(folder: Path, checkout: Path, commit: str, development: bool, repository: str) -> bool:
    """Fetch the template source at ``commit`` into ``folder``, unless it is there already;
    whether it fetched. It reads the repository that ``checkout``'s source record names. A failed
    fetch leaves no folder behind, so the next one starts clean."""
    if gitops.is_checkout_root(folder) and gitops.commit_of(folder) == commit:
        return False
    try:
        gitops.remove(folder)
        record = SourceRecord.read(checkout)
        if record is None:
            raise failed(f"{repository}'s copy has no template source record.")
        gitops.fetch_commit(
            folder, record.development_url if development else record.release_url, commit
        )
    except BaseException as error:
        try:
            gitops.remove(folder)
        except OSError:
            pass  # the next fetch removes it before fetching again
        if isinstance(error, Stop):
            raise Stop(
                error.status,
                f"{repository}'s target source couldn't be fetched: {error.message}",
                **error.detail,
            ) from None
        if isinstance(error, OSError):
            raise failed(f"{repository}'s target source couldn't be fetched: {error}") from None
        raise
    return True


def fetch_all(repositories: Sequence[str], fetch_one: Callable[[str], bool]) -> int:
    """Fetch every repository's target source in parallel; how many were fetched. All failures
    stop together."""

    def attempt(repository: str) -> tuple[bool, Stop | None]:
        try:
            return fetch_one(repository), None
        except Stop as stop:
            return False, stop

    with ThreadPoolExecutor(max_workers=max(len(repositories), 1)) as pool:
        results = list(pool.map(attempt, repositories))
    failures = [stop for _, stop in results if stop is not None]
    if failures:
        said = [
            stop.message if stop.message.endswith(".") else f"{stop.message}." for stop in failures
        ]
        raise Stop(
            "failed",
            " ".join(said) + " Nothing has changed.",
            reason="transient"
            if any(stop.detail.get("reason") == "transient" for stop in failures)
            else "fetch",
        )
    return sum(new for new, _ in results)


def copy_notes(
    releases: Releases,
    target: str,
    start: str | None,
    sources: dict[str, Path],
    destination: Callable[[str, str], Path],
) -> list[Path]:
    """Copy each template's release notes for the published Platform Versions after ``start`` up
    to ``target``, in version order; the files copied. ``sources`` maps each template to its
    source at the target. Without ``start``, only the target's notes are copied."""
    versions = [
        version
        for version in releases.published()
        if start is not None and version_key(start) < version_key(version) < version_key(target)
    ] + [target]
    copied = []
    for version in versions:
        for repository, source in sources.items():
            found = source / "docs" / "releases" / f"{version}.md"
            if found.is_file():
                copied.append(destination(repository, version))
                shutil.copyfile(found, copied[-1])
    return copied
