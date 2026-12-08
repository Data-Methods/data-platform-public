"""Release Manifests: one small file per Platform Version, read through Git.

Each is `platform-releases/<Platform Version>.json` in `data-platform-public`, tagged
`platform-release/<Platform Version>`. A shallow fetch reads it into `.dp-instance/releases.git`,
so Git's own TLS and proxy settings apply. Release tags never move, so a fetched manifest is
kept, and a tag that moved stops every command.

A manifest names the contract number its components speak, `interface`, and the dp-instance that
runs it, `dp_instance`. One at a newer schema, or at a contract number this dp-instance doesn't
read, stops whatever reads it and names how to install a dp-instance that can. A release below
Platform 2026.9.0, whose manifest is at an older schema, is one this dp-instance neither runs nor
upgrades: reading it stops, naming the dp-instance that upgrades it (`below`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from . import declaration, gitops, installed, processes
from .outcome import UNREAD, Stop, failed

RELEASES_URL = "https://github.com/Data-Methods/data-platform-public.git"
TAG_PREFIX = "refs/tags/platform-release/"
TOOL_TAG_PREFIX = "refs/tags/dp-instance/"
# The manifest schema this dp-instance reads.
SCHEMA = 3
# The dp-instance that upgrades an instance on a release below Platform 2026.9.0, and the release
# it upgrades to.
BELOW_TOOL, BELOW_STOP = "8.0.0", "2026.9.0"
# The stop reason for a release below Platform 2026.9.0.
BELOW = "older-platform"
VERSION = re.compile(r"^(\d{4})\.(\d+)\.(\d+)$")
TEMPLATE_KEY = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
COMPONENT_KEY = re.compile(r"^[a-z][a-z0-9_-]*$")
COMMAND = re.compile(r"^[a-z][a-z0-9-]*$")
# A GitHub repository as a manifest's `dp_instance` names it: `OWNER/NAME`.
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# One source in the origin of a manifest built from sources: a template and its short commit.
SOURCE = re.compile(r"([a-z][a-z0-9]*(?:-[a-z0-9]+)*) at [0-9a-f]{7}")


def version_key(version: str) -> tuple[int, int, int]:
    match = VERSION.fullmatch(version)
    if match is None:
        raise ValueError(f"{version} isn't a Platform Version (YYYY.N.P).")
    year, number, fix = match.groups()
    return int(year), int(number), int(fix)


def family(version: str) -> tuple[int, int]:
    """The family a Platform Version shares with its fix releases, such as 2026.9.0 and 2026.9.1."""
    return version_key(version)[:2]


def install_spec(revision: str, *, development: bool = False) -> str:
    """The source uv installs dp-instance from, at a revision of the public repository.

    A candidate's dp-instance is a commit of the development repository instead.
    """
    repository = "data-platform-public-dev" if development else "data-platform-public"
    return f"git+https://github.com/Data-Methods/{repository}@{revision}#subdirectory=tools/dp-instance"


def tool_tag(version: str) -> str:
    """The tag of a published dp-instance version."""
    return f"dp-instance/{version}"


def published(origin: str) -> bool:
    """Whether a manifest came from a release tag rather than a candidate file."""
    return origin.startswith(TAG_PREFIX.removeprefix("refs/tags/"))


def sources_said(sources: Mapping[str, str]) -> str:
    """Sources as the origin of the manifest built from them names them, sorted by template:
    `data-platform-infrastructure at 1a2b3c4`, several joined with ` and `."""
    return " and ".join(
        f"{template} at {commit[:7]}" for template, commit in sorted(sources.items())
    )


def sourced(origin: str) -> tuple[str, ...]:
    """The templates whose sources a manifest's origin names, as `sources_said` writes them; none
    for a manifest that came from a release tag or a candidate file."""
    found = [SOURCE.fullmatch(part) for part in origin.split(" and ")]
    return tuple(match.group(1) for match in found if match) if all(found) else ()


def reader(document: dict, origin: str) -> str:
    """The command that installs the dp-instance a manifest this one can't read names: by its
    Platform Version for a published release, else by its file."""
    if published(origin):
        return f"dp-instance self update --to {document.get('platform_version')}"
    return f"dp-instance self update --to {origin}"


def minimum_of(document: dict) -> str | None:
    """The oldest dp-instance a manifest's release names as running it, if it names one."""
    named = document.get("dp_instance")
    minimum = named.get("minimum") if isinstance(named, dict) else None
    return minimum if isinstance(minimum, str) and installed.VERSION.fullmatch(minimum) else None


@dataclass(frozen=True)
class Component:
    key: str
    command: str


@dataclass(frozen=True)
class Repository:
    key: str
    components: tuple[Component, ...]

    @property
    def owner(self) -> Component:
        """The repository's Repository Owner, its first component."""
        return self.components[0]


@dataclass(frozen=True)
class Manifest:
    platform_version: str
    sources: dict[str, str]
    order: tuple[Repository, ...]
    text: str
    origin: str
    # The contract number its release's components speak.
    interface: int = declaration.INTERFACE
    # The oldest dp-instance that runs its release, as a published release names it.
    minimum: str | None = None

    @property
    def change(self) -> str:
        """The name of an upgrade to this release, used for its branch and pull requests."""
        return f"Platform {self.platform_version}"

    def repository(self, key: str) -> Repository | None:
        return next((item for item in self.order if item.key == key), None)

    def listed(self, members: Collection[str]) -> Manifest:
        """The release narrowed to the instance's components, ``members``, in their order.

        A repository left with no component is dropped.
        """
        order = tuple(
            Repository(item.key, kept)
            for item in self.order
            if (
                kept := tuple(
                    component for component in item.components if component.key in members
                )
            )
        )
        return replace(self, order=order)


def listed_component(item: object) -> Component | None:
    """A component as a manifest lists it, a Release Manifest in its order or a template's own in
    its `components`: its key and its command. None for anything else."""
    if not isinstance(item, dict):
        return None
    key, command = item.get("key"), item.get("command")
    if not isinstance(key, str) or COMPONENT_KEY.fullmatch(key) is None:
        return None
    if not isinstance(command, str) or COMMAND.fullmatch(command) is None:
        return None
    return Component(key, command)


def _require(condition: bool, origin: str, message: str) -> None:
    if not condition:
        raise failed(f"The manifest {origin} is invalid: {message}.")


def commit_of(document: dict, origin: str) -> str | None:
    """The full dp-instance development commit a Candidate Manifest names, if any.

    A published manifest's is ignored, so a release always runs a published dp-instance.
    """
    found = None if published(origin) else document.get("dp_instance_commit")
    return found if isinstance(found, str) and gitops.COMMIT.fullmatch(found) else None


@dataclass(frozen=True)
class Tool:
    """The dp-instance a manifest names: what uv installs, and its version when the manifest
    says it, which for a published release's `minimum` is the oldest that runs it."""

    spec: str
    version: str | None
    minimum: bool = False


def dp_instance_entry(text: str, origin: str) -> Tool | None:
    """The dp-instance a manifest's raw JSON names, read before its schema is checked, so a
    manifest this dp-instance can't read still names the one that can; None when it names none."""
    try:
        document = json.loads(text)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    named = document.get("dp_instance")
    if isinstance(named, dict):
        repo, commit, version = named.get("repo"), named.get("commit"), named.get("version")
        if (
            isinstance(repo, str)
            and REPO.fullmatch(repo)
            and isinstance(commit, str)
            and gitops.COMMIT.fullmatch(commit)
            and isinstance(version, str)
            and installed.VERSION.fullmatch(version)
        ):
            spec = f"git+https://github.com/{repo}@{commit}#subdirectory=tools/dp-instance"
            return Tool(spec, version)
        minimum = minimum_of(document)
        if minimum is not None:
            return Tool(install_spec(tool_tag(minimum)), minimum, minimum=True)
    commit = commit_of(document, origin)
    return Tool(install_spec(commit, development=True), None) if commit is not None else None


def speaks(document: dict) -> object:
    """The contract number a manifest's components speak."""
    return document.get("interface")


def unread(document: dict) -> str | None:
    """Why this dp-instance can't read a manifest that a newer one may, or None if it can."""
    schema, interface = document.get("schema_version"), speaks(document)
    if isinstance(schema, int) and schema > SCHEMA:
        return f"is at schema version {schema}"
    if (
        schema == SCHEMA
        and type(interface) is int
        and interface > 0
        and interface != declaration.INTERFACE
    ):
        return f"speaks contract number {interface}"
    return None


def below(document: dict) -> Stop | None:
    """The stop for a manifest at an older schema, a release below Platform 2026.9.0, which this
    dp-instance neither runs nor upgrades; None for any other."""
    schema = document.get("schema_version")
    if type(schema) is not int or not 0 < schema < SCHEMA:
        return None
    return Stop(
        "failed",
        f"This instance runs Platform {document.get('platform_version')}, which this dp-instance "
        f"doesn't upgrade. Install dp-instance {BELOW_TOOL}, `uv tool install --reinstall "
        f'"{install_spec(tool_tag(BELOW_TOOL))}"`, then run `dp-instance prepare --to '
        f"{BELOW_STOP}`. Nothing has changed.",
        reason=BELOW,
    )


def parse(text: str, origin: str) -> Manifest:
    """Read and check a target manifest; ``origin`` names where it came from."""
    try:
        document = json.loads(text)
    except ValueError:
        raise failed(f"The manifest {origin} isn't JSON.") from None
    _require(isinstance(document, dict), origin, "it isn't a JSON object")
    newer = unread(document)
    if newer is not None:
        raise Stop(
            "failed",
            f"The manifest {origin} {newer}, which this dp-instance doesn't read. Install the "
            f"dp-instance that reads it: `{reader(document, origin)}`.",
            reason=UNREAD,
        )
    stop = below(document)
    if stop is not None:
        raise stop
    _require(document.get("schema_version") == SCHEMA, origin, f"schema_version must be {SCHEMA}")
    interface = speaks(document)
    if type(interface) is not int or interface <= 0:
        raise failed(
            f"The manifest {origin} is invalid: interface must be the contract number the release "
            "speaks."
        )
    version = document.get("platform_version")
    _require(
        isinstance(version, str) and VERSION.fullmatch(version) is not None,
        origin,
        "platform_version must be YYYY.N.P",
    )
    _require(
        commit_of(document, origin) is not None
        or published(origin)
        or document.get("dp_instance_commit") is None,
        origin,
        "dp_instance_commit must be a full commit SHA",
    )
    sources = document.get("sources")
    _require(isinstance(sources, dict) and bool(sources), origin, "sources must name templates")
    for key, value in sources.items():
        _require(TEMPLATE_KEY.fullmatch(key) is not None, origin, f"{key!r} isn't a template key")
        _require(
            isinstance(value, str) and gitops.COMMIT.fullmatch(value) is not None,
            origin,
            f"sources.{key} must be a full commit SHA",
        )
    order = document.get("order")
    _require(isinstance(order, list) and bool(order), origin, "order must list repositories")
    repositories = []
    for item in order:
        _require(isinstance(item, dict), origin, "each order entry must be an object")
        key = item.get("repository")
        _require(key in sources, origin, f"order names {key!r}, which sources doesn't")
        components = item.get("components")
        _require(
            isinstance(components, list) and bool(components),
            origin,
            f"{key} must list its components",
        )
        found = [listed_component(component) for component in components]
        parsed = tuple(component for component in found if component is not None)
        _require(
            len(parsed) == len(found),
            origin,
            f"{key}'s components must each have a key and a command",
        )
        keys = [component.key for component in parsed]
        _require(len(set(keys)) == len(keys), origin, f"{key} lists a component twice")
        repositories.append(Repository(key, parsed))
    keys = [item.key for item in repositories]
    _require(len(set(keys)) == len(keys), origin, "order lists a repository twice")
    # Keys must be unique across repositories: other components name outputs `<component>/<name>`.
    components = [component.key for item in repositories for component in item.components]
    _require(
        len(set(components)) == len(components),
        origin,
        "order lists a component in two repositories",
    )
    _require(set(keys) == set(sources), origin, "order and sources must name the same templates")
    # A manifest built from sources keeps the oldest dp-instance of the release it was built on.
    minimum = minimum_of(document) if published(origin) or sourced(origin) else None
    return Manifest(version, dict(sources), tuple(repositories), text, origin, interface, minimum)


def read_file(path: Path) -> Manifest:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise failed(f"Can't read the manifest {path}: {error.strerror or error}.") from None
    return parse(text, str(path))


def tool_versions(refs: dict[str, str]) -> list[str]:
    """The dp-instance versions a listing of data-platform-public's tags names, oldest first."""
    found = [
        name.removeprefix(TOOL_TAG_PREFIX) for name in refs if name.startswith(TOOL_TAG_PREFIX)
    ]
    return sorted((item for item in found if installed.VERSION.fullmatch(item)), key=installed.key)


class Releases:
    """The published manifests, cached in a bare repository in `.dp-instance/`."""

    def __init__(self, cache: Path):
        self.cache = cache
        self._refs: dict[str, str] | None = None
        self._published: dict[str, str] | None = None
        self._documents: list[tuple[str, dict]] | None = None

    def _ready(self) -> None:
        if not (self.cache / "HEAD").exists():
            self.cache.mkdir(parents=True, exist_ok=True)
            gitops.git("init", "--quiet", "--bare", str(self.cache))

    @property
    def _named(self) -> tuple[str, str]:
        """The Git arguments that name the cache.

        Git won't find a bare repository from its working folder where `safe.bareRepository` is
        `explicit`.
        """
        return "--git-dir", str(self.cache)

    def _has(self, version: str) -> processes.Completed:
        """The commit the cache holds as a release's tag, when it holds one."""
        return gitops.git(
            *self._named,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{TAG_PREFIX}{version}^{{commit}}",
            check=False,
        )

    def refs(self) -> dict[str, str]:
        """The release tags and dp-instance's version tags, listed once."""
        if self._refs is None:
            self._refs = gitops.remote_refs(RELEASES_URL, f"{TAG_PREFIX}*", f"{TOOL_TAG_PREFIX}*")
        return self._refs

    def published(self) -> dict[str, str]:
        """Every published Platform Version and the commit its tag names, oldest first."""
        if self._published is None:
            found = {}
            for name, sha in self.refs().items():
                version = name.removeprefix(TAG_PREFIX)
                if name.startswith(TAG_PREFIX) and VERSION.fullmatch(version):
                    found[version] = sha
            self._published = dict(sorted(found.items(), key=lambda item: version_key(item[0])))
        return self._published

    def tools(self) -> list[str]:
        """Every published dp-instance version, oldest first."""
        return tool_versions(self.refs())

    def text(self, version: str) -> str:
        """The manifest of a published Platform Version, fetched once."""
        published = self.published()
        if version not in published:
            shown = ", ".join(published) or "none yet"
            raise failed(f"Platform {version} isn't published. Published: {shown}.")
        self._ready()
        tag = f"{TAG_PREFIX}{version}"
        local = self._has(version)
        if local.ok and local.stdout.strip() != published[version]:
            raise failed(
                f"The tag platform-release/{version} moved: it named {local.stdout.strip()} "
                f"and now names {published[version]}. Release tags never move; tell Data Methods."
            )
        if not local.ok:
            gitops.remote_git(
                *self._named,
                "fetch",
                "--quiet",
                "--depth=1",
                "--no-tags",
                RELEASES_URL,
                f"{tag}:{tag}",
            )
            if self._has(version).stdout.strip() != published[version]:
                raise failed(f"The fetched platform-release/{version} isn't the published commit.")
        content = gitops.git(
            *self._named, "show", f"{tag}:platform-releases/{version}.json", check=False
        )
        if not content.ok:
            raise failed(f"platform-release/{version} holds no platform-releases/{version}.json.")
        return content.stdout

    def fetch_all(self) -> None:
        """Fetch every published manifest not fetched yet, in one shallow fetch."""
        published = self.published()
        self._ready()
        missing = [version for version in published if not self._has(version).ok]
        if missing:
            refspecs = [f"{TAG_PREFIX}{version}:{TAG_PREFIX}{version}" for version in missing]
            gitops.remote_git(
                *self._named, "fetch", "--quiet", "--depth=1", "--no-tags", RELEASES_URL, *refspecs
            )

    def documents(self) -> list[tuple[str, dict]]:
        """Every published manifest's raw JSON, newest first, read once per command.

        An instance's records are matched against these whatever their schema, before any is
        parsed as a run's target.
        """
        if self._documents is None:
            self.fetch_all()
            found = []
            for version in reversed(list(self.published())):
                try:
                    document = json.loads(self.text(version))
                except ValueError:
                    continue
                if isinstance(document, dict):
                    found.append((version, document))
            self._documents = found
        return self._documents

    def document(self, version: str) -> dict:
        """A published manifest's raw JSON; empty when it isn't a JSON object."""
        try:
            document = json.loads(self.text(version))
        except ValueError:
            return {}
        return document if isinstance(document, dict) else {}

    def unread(self, version: str) -> str | None:
        """Why this dp-instance can't read a published manifest that a newer one may, or None."""
        try:
            document = json.loads(self.text(version))
        except ValueError:
            return None
        return unread(document) if isinstance(document, dict) else None

    def released(self, template: str, commit: str) -> bool:
        """Whether a published manifest names ``commit`` as a Template Release of ``template``."""
        return any(
            isinstance(document.get("sources"), dict)
            and document["sources"].get(template) == commit
            for _, document in self.documents()
        )

    def manifest(self, version: str) -> Manifest:
        manifest = parse(self.text(version), f"platform-release/{version}")
        if manifest.platform_version != version:
            raise failed(
                f"platform-release/{version} holds the manifest of {manifest.platform_version}."
            )
        return manifest

    def families(self) -> list[tuple[int, int]]:
        return sorted({family(version) for version in self.published()})

    def latest_of(self, wanted: tuple[int, int]) -> str | None:
        """The newest published release of a family."""
        found = [version for version in self.published() if family(version) == wanted]
        return found[-1] if found else None
