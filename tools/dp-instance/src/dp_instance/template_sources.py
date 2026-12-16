"""Fetch each repository's template source at a target, which prepare upgrades from and preflight
checks against.

Each source comes from the repository its manifest entry names: a template's Release Repository,
or its Development Repository, read through the development key, for a candidate's commit built
since its last Template Release or a source `--source` names. Every source is fetched with Git at
once, each into its own folder. Only the target's sources are kept: an earlier target's folder
goes, with its environment.
"""

from __future__ import annotations

import shutil
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import gitops, targets, template_access
from .instance import Instance, SourceRecord
from .manifest import Entry, Manifest, Releases, base, version_key
from .outcome import Stop, failed

# Where a template bundles the Template Engine.
ENGINE = Path("tools", "dp-template-engine", "pyproject.toml")


def from_development(manifest: Manifest, repository: str) -> bool:
    """Whether the target's source comes from the template's Development Repository, as its entry
    names it."""
    entry = manifest.templates[repository]
    return entry.version is None or entry.repo.endswith(gitops.DEVELOPMENT_SUFFIX)


def check_development_keys(
    instance: Instance, manifest: Manifest, repositories: Sequence[str]
) -> None:
    """Stop before anything is fetched when a template's source comes from its Development
    Repository and this workstation has no development key for it, the only way a candidate or
    a source reads it."""
    needed = [key for key in repositories if from_development(manifest, key)]
    require_development_keys(instance, needed, "A source" if manifest.sources else "A candidate")


def require_development_keys(instance: Instance, templates: Sequence[str], reader: str) -> None:
    """Stop when this workstation has no development key for one of ``templates``, which
    ``reader``, `A candidate` or `A source`, reads its Development Repository through."""
    missing = [
        key
        for key in templates
        if not template_access.Access(
            instance.key, key + gitops.DEVELOPMENT_SUFFIX
        ).private.is_file()
    ]
    if not missing:
        return
    raise Stop(
        "failed",
        f"{reader} reads each development repository only through its key, and this workstation "
        f"has none for {', '.join(missing)}; nothing has changed. Set each up with "
        + ", ".join(f"`dp-instance template-access setup {key} --development`" for key in missing)
        + ".",
        reason="development-keys",
        missing=missing,
    )


def resolve(urls: Mapping[str, str], named: Mapping[str, str]) -> dict[str, str]:
    """Each named template's source commit: a full commit SHA as given, and a branch as the
    template's Development Repository, at its URL in ``urls``, holds it."""
    commits = {}
    for template, ref in named.items():
        if gitops.COMMIT.fullmatch(ref):
            commits[template] = ref
            continue
        name = f"refs/heads/{ref}"
        found = gitops.remote_refs(urls[template], name).get(name)
        if found is None:
            raise failed(
                f"{template}'s Development Repository has no branch {ref}; nothing has changed."
            )
        commits[template] = found
    return commits


def development_repo(record: SourceRecord) -> str:
    """The template's Development Repository, `OWNER/NAME`, from a record naming either."""
    if record.repository.endswith(gitops.DEVELOPMENT_SUFFIX):
        return record.repository
    return record.repository + gitops.DEVELOPMENT_SUFFIX


def on_sources(
    instance: Instance,
    on: Manifest,
    recorded: Mapping[str, SourceRecord],
    named: Mapping[str, str],
) -> Manifest:
    """The target `--source` names for the instance's own repositories: the release `main` is
    on, ``on``, with each named template at the commit its branch or SHA names.

    A workstation without a named template's development key stops before any repository is
    asked.
    """
    unmapped = sorted(template for template in named if template not in recorded)
    if unmapped:
        raise failed(
            f"The repository map holds no {', '.join(unmapped)}, so --source can't name "
            f"{'it' if len(unmapped) == 1 else 'them'}; nothing has changed."
        )
    require_development_keys(instance, sorted(named), "A source")
    urls = {template: recorded[template].development_url for template in named}
    commits = resolve(urls, named)
    sources = {
        template: Entry(development_repo(recorded[template]), commit, None)
        for template, commit in commits.items()
    }
    return targets.on_sources(on, sources)


def engine_version(folder: Path) -> str | None:
    """The Template Engine version a template's source or a repository's copy bundles; None when
    it names none."""
    try:
        text = (folder / ENGINE).read_text(encoding="utf-8")
        return str(tomllib.loads(text)["project"]["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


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
    to ``target``, in version order; the files copied. A candidate's notes are its release's.
    ``sources`` maps each template to its source at the target. Without ``start``, only the
    target's notes are copied."""
    release = base(target)
    versions = [
        version
        for version in releases.published()
        if start is not None
        and version_key(base(start)) < version_key(version) < version_key(release)
    ] + [release]
    copied = []
    for version in versions:
        for repository, source in sources.items():
            found = source / "docs" / "releases" / f"{version}.md"
            if found.is_file():
                copied.append(destination(repository, version))
                shutil.copyfile(found, copied[-1])
    return copied
