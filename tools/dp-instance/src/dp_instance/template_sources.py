"""Fetch each repository's template source at a target, which prepare upgrades from and preflight
checks against.

A published release's sources come from each template's Release Repository. So does a
candidate's, where a published Release Manifest names its commit; otherwise it comes from the
template's Development Repository, through the development key. A source `--source` names always
comes from the Development Repository, where a branch names its commit. Every source is fetched
with Git at once, each into its own folder. Only the target's sources are kept: an earlier
target's folder goes, with its environment.

A template that joins from a source, and that the release `main` is on doesn't name, lists its
components, each with its command, in its own template manifest: they are its entry in the
release's order (`joining`).
"""

from __future__ import annotations

import json
import shutil
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import gitops, places, targets, template_access
from .instance import Instance, SourceRecord
from .manifest import (
    Manifest,
    Releases,
    Repository,
    listed_component,
    sourced,
    sources_said,
    version_key,
)
from .outcome import Stop, failed

# Where a template bundles the Template Engine.
ENGINE = Path("tools", "dp-template-engine", "pyproject.toml")
# A template's own manifest, and its schema version that lists the template's components.
TEMPLATE_MANIFEST = Path(".dp-template", "template-manifest.json")
TEMPLATE_MANIFEST_SCHEMA = 3


def from_development(
    releases: Releases, manifest: Manifest, channel: str | None, repository: str
) -> bool:
    """Whether the target's source comes from the template's Development Repository: a source
    `--source` named, or a candidate's commit that no published Release Manifest names."""
    if repository in sourced(manifest.origin):
        return True
    return channel != "stable" and not releases.released(repository, manifest.sources[repository])


def check_development_keys(
    instance: Instance,
    releases: Releases,
    manifest: Manifest,
    channel: str | None,
    repositories: Sequence[str],
) -> None:
    """Stop before anything is fetched when a template's source comes from its Development
    Repository and this workstation has no development key for it, the only way a candidate or
    a source reads it."""
    needed = [key for key in repositories if from_development(releases, manifest, channel, key)]
    require_development_keys(
        instance, needed, "A source" if sourced(manifest.origin) else "A candidate"
    )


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


def on_sources(
    instance: Instance,
    on: Manifest,
    recorded: Mapping[str, SourceRecord],
    named: Mapping[str, str],
) -> tuple[Manifest, str]:
    """The target `--source` names for the instance's own repositories: the release `main` is
    on, ``on``, with each named template at the commit its branch or SHA names.

    A workstation without a named template's development key stops before any repository is
    asked.
    """
    targets.check_sources(on, named)
    unmapped = sorted(template for template in named if template not in recorded)
    if unmapped:
        raise failed(
            f"The repository map holds no {', '.join(unmapped)}, so --source can't name "
            f"{'it' if len(unmapped) == 1 else 'them'}; nothing has changed."
        )
    require_development_keys(instance, sorted(named), "A source")
    urls = {template: recorded[template].development_url for template in named}
    return targets.on_sources(on, resolve(urls, named)), "canary"


def joining(instance: Instance, on: Manifest, template: str, url: str, commit: str) -> Repository:
    """The entry a template takes in the order of the release `main` is on, ``on``, which doesn't
    name it: the components its own manifest lists at ``commit`` of its Development Repository,
    at ``url``.

    The source is fetched as a target's is, read and removed.
    """
    source = sources_said({template: commit})
    folder = instance.own(places.SOURCE, template)
    try:
        gitops.remove(folder)
        gitops.fetch_commit(folder, url, commit)
        file = folder / TEMPLATE_MANIFEST
        text = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else None
    except Stop as stop:
        said = stop.message if stop.message.endswith(".") else f"{stop.message}."
        raise Stop(
            stop.status, f"{source} couldn't be fetched: {said} Nothing was made.", **stop.detail
        ) from None
    except OSError as error:
        raise failed(f"{source} couldn't be fetched: {error}. Nothing was made.") from None
    finally:
        try:
            gitops.remove(folder)
        except OSError:
            pass  # the next prepare removes it
    if text is None:
        raise failed(
            f"{source} has no {TEMPLATE_MANIFEST.as_posix()}, which lists its components; nothing "
            "was made."
        )
    return listed(template, text, commit, on)


def listed(template: str, text: str, commit: str, on: Manifest) -> Repository:
    """The components a template's own manifest, ``text`` at ``commit``, lists, in the
    repository's own order, its owner first, as the template's entry in the order of ``on``.

    Each key and command is checked as a Release Manifest's is, and a key ``on`` has already is
    refused. A manifest at another schema version lists none this dp-instance reads, and one that
    names another template is another template's source.
    """
    manifest = f"The template manifest of {sources_said({template: commit})}"
    try:
        document = json.loads(text)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise failed(f"{manifest} isn't a JSON object; nothing was made.")
    schema = document.get("schema_version")
    if type(schema) is not int or schema != TEMPLATE_MANIFEST_SCHEMA:
        found = (
            f"is at schema version {schema}" if type(schema) is int else "names no schema version"
        )
        raise failed(
            f"{manifest} {found}, and a template lists its components at schema version "
            f"{TEMPLATE_MANIFEST_SCHEMA}; nothing was made."
        )
    key = document.get("template_repository_key")
    if key != template:
        found = f"names the template {key}" if isinstance(key, str) and key else "names no template"
        raise failed(f"{manifest} {found}, and component init names {template}; nothing was made.")
    items = document.get("components")
    if not isinstance(items, list) or not items:
        raise failed(f"{manifest} lists no components; nothing was made.")
    components = []
    for item in items:
        component = listed_component(item)
        if component is None:
            raise failed(
                f"{manifest} lists {json.dumps(item)}, which isn't a component's key and command; "
                "nothing was made."
            )
        components.append(component)
    keys = [component.key for component in components]
    twice = sorted({key for key in keys if keys.count(key) > 1})
    if twice:
        raise failed(f"{manifest} lists {', '.join(twice)} twice; nothing was made.")
    # Keys are unique across repositories: other components name outputs `<component>/<name>`.
    held = {
        component.key: repository.key
        for repository in on.order
        for component in repository.components
    }
    taken = [f"{key}, which {held[key]} has" for key in keys if key in held]
    if taken:
        raise failed(
            f"{manifest} lists {' and '.join(taken)} in {targets.title(on)}; nothing was made."
        )
    return Repository(template, tuple(components))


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
