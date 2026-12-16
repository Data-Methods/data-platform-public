"""Release Manifests: one small file per Platform Version, read through Git.

Each is `platform-releases/<Platform Version>.json` in `data-platform-public`, tagged
`platform-release/<Platform Version>`. A shallow fetch reads it into `.dp-instance/releases.git`,
so Git's own TLS and proxy settings apply. Release tags never move, so a fetched manifest is
kept, and a tag that moved stops every command.

A manifest names the dp-instance that runs its release and each template's repository, commit and
Template Version. One at a newer schema stops whatever reads it and names how to install a
dp-instance that can; one at an older schema names the dp-instance that upgrades to it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import gitops, installed, processes
from .outcome import UNREAD, Stop, failed

RELEASES_URL = "https://github.com/Data-Methods/data-platform-public.git"
TAG_PREFIX = "refs/tags/platform-release/"
TOOL_TAG_PREFIX = "refs/tags/dp-instance/"
# The manifest schema this dp-instance reads.
SCHEMA = 4
# The stop reason for a manifest an earlier dp-instance reads.
OLDER = "older-platform"
# A Platform Version, YYYY.N.P, or a candidate's, YYYY.N.P-rc.N, with no leading zero. It,
# `version_key`, `base`, `family` and `candidate_number` mirror the Template Engine's
# `contracts`, which dp-instance doesn't depend on; both test the same table of versions.
VERSION = re.compile(r"^([0-9]{4})\.([1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-rc\.([1-9][0-9]*))?$")
TEMPLATE_KEY = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
# A GitHub repository as a manifest names it: `OWNER/NAME`.
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A Template Version.
TEMPLATE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def _version(version: str) -> re.Match[str]:
    match = VERSION.fullmatch(version)
    if match is None:
        raise ValueError(f"{version} isn't a Platform Version (YYYY.N.P or YYYY.N.P-rc.N).")
    return match


def version_key(version: str) -> tuple[int, int, int, int, int]:
    """The order of Platform Versions, SemVer's precedence: each candidate before its release."""
    year, number, fix, candidate = _version(version).groups()
    if candidate is None:
        return int(year), int(number), int(fix), 1, 0
    return int(year), int(number), int(fix), 0, int(candidate)


def base(version: str) -> str:
    """The Platform Version without its candidate suffix, the release a candidate becomes."""
    return ".".join(_version(version).groups()[:3])


def family(version: str) -> tuple[int, int]:
    """The family a Platform Version shares with its fix releases and their candidates, such as
    2026.9.0, 2026.9.1-rc.1 and 2026.9.1."""
    year, number, _, _ = _version(version).groups()
    return int(year), int(number)


def candidate_number(version: str) -> int | None:
    """The number of the candidate a Platform Version names, or None for a release."""
    number = _version(version).group(4)
    return None if number is None else int(number)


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
    """Sources as a run's title names them, sorted by template: `data-platform-infrastructure at
    1a2b3c4`, several joined with ` and `."""
    return " and ".join(
        f"{template} at {commit[:7]}" for template, commit in sorted(sources.items())
    )


def reader(document: dict, origin: str) -> str:
    """The command that installs the dp-instance a manifest this one can't read names: by its
    Platform Version for a published release, else by its file."""
    if published(origin):
        return f"dp-instance self update --to {document.get('platform_version')}"
    return f"dp-instance self update --to {origin}"


def minimum_of(document: dict) -> str | None:
    """The oldest dp-instance a schema 3 manifest's release names as running it, if it names
    one."""
    named = document.get("dp_instance")
    minimum = named.get("minimum") if isinstance(named, dict) else None
    return minimum if isinstance(minimum, str) and installed.VERSION.fullmatch(minimum) else None


@dataclass(frozen=True)
class Entry:
    """A repository at an exact commit: where to fetch it, `OWNER/NAME`, the commit, and its
    version, None for a template at a source."""

    repo: str
    commit: str
    version: str | None


@dataclass(frozen=True)
class Manifest:
    """A release a command runs: a Release or Candidate Manifest, or the one `main` stands at,
    which names no dp-instance."""

    platform_version: str
    dp_instance: Entry | None
    templates: dict[str, Entry]
    text: str
    origin: str

    @property
    def change(self) -> str:
        """The name of an upgrade to this release, used for its branch and pull requests."""
        return f"Platform {self.platform_version}"

    @property
    def sources(self) -> dict[str, str]:
        """Each template at a source, a commit no Template Version names, with its commit."""
        return {key: entry.commit for key, entry in self.templates.items() if entry.version is None}

    def commit(self, template: str) -> str | None:
        found = self.templates.get(template)
        return found.commit if found is not None else None


def dumps(platform_version: str, dp_instance: Entry | None, templates: Mapping[str, Entry]) -> str:
    """A manifest's text: its fields in order, template keys sorted, two-space JSON."""
    document: dict = {"schema_version": SCHEMA, "platform_version": platform_version}
    if dp_instance is not None:
        document["dp_instance"] = vars(dp_instance)
    document["templates"] = {key: vars(templates[key]) for key in sorted(templates)}
    return json.dumps(document, indent=2) + "\n"


def built(
    platform_version: str,
    dp_instance: Entry | None,
    templates: Mapping[str, Entry],
    origin: str,
) -> Manifest:
    """A manifest built from its parts rather than read from a file."""
    text = dumps(platform_version, dp_instance, templates)
    return Manifest(platform_version, dp_instance, dict(sorted(templates.items())), text, origin)


@dataclass(frozen=True)
class Tool:
    """The dp-instance a manifest names: what uv installs, its version when the manifest says it,
    whether that version is a schema 3 release's oldest, and the commit it names."""

    spec: str
    version: str | None
    minimum: bool = False
    commit: str | None = None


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
    if not isinstance(named, dict):
        return None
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
        return Tool(spec, version, commit=commit)
    minimum = minimum_of(document)
    if minimum is not None:
        return Tool(install_spec(tool_tag(minimum)), minimum, minimum=True)
    return None


def unread(document: dict) -> str | None:
    """Why this dp-instance can't read a manifest that a newer one may, or None if it can."""
    schema = document.get("schema_version")
    if type(schema) is int and schema > SCHEMA:
        return f"is at schema version {schema}"
    return None


def older(document: dict) -> Stop | None:
    """The stop for a manifest at an older schema, which an earlier dp-instance upgrades to;
    None for any other."""
    schema = document.get("schema_version")
    if type(schema) is not int or not 0 < schema < SCHEMA:
        return None
    version = document.get("platform_version")
    return Stop(
        "failed",
        f"Platform {version}'s manifest is for an earlier dp-instance. Run `dp-instance self "
        f"update --to {version}`, which installs the one that upgrades to it. Nothing has changed.",
        reason=OLDER,
    )


def _require(condition: bool, origin: str, message: str) -> None:
    if not condition:
        raise failed(f"The manifest {origin} is invalid: {message}.")


def _entry(found: object, origin: str, name: str, version: re.Pattern[str]) -> Entry:
    """One `{repo, commit, version}` entry, checked as the Command Center writes it."""
    _require(isinstance(found, dict), origin, f"{name} must be an object")
    assert isinstance(found, dict)
    repo, commit, named = found.get("repo"), found.get("commit"), found.get("version")
    _require(
        isinstance(repo, str) and REPO.fullmatch(repo) is not None,
        origin,
        f"{name}.repo must be OWNER/NAME",
    )
    _require(
        isinstance(commit, str) and gitops.COMMIT.fullmatch(commit) is not None,
        origin,
        f"{name}.commit must be a full commit SHA",
    )
    _require(
        isinstance(named, str) and version.fullmatch(named) is not None,
        origin,
        f"{name}.version must be a version",
    )
    return Entry(str(repo), str(commit), str(named))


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
    stop = older(document)
    if stop is not None:
        raise stop
    _require(document.get("schema_version") == SCHEMA, origin, f"schema_version must be {SCHEMA}")
    version = document.get("platform_version")
    _require(
        isinstance(version, str) and VERSION.fullmatch(version) is not None,
        origin,
        "platform_version must be YYYY.N.P or YYYY.N.P-rc.N",
    )
    dp_instance = _entry(document.get("dp_instance"), origin, "dp_instance", installed.VERSION)
    found = document.get("templates")
    _require(isinstance(found, dict) and bool(found), origin, "templates must name templates")
    templates = {}
    for key, value in found.items():
        _require(TEMPLATE_KEY.fullmatch(key) is not None, origin, f"{key!r} isn't a template key")
        templates[key] = _entry(value, origin, f"templates.{key}", TEMPLATE_VERSION)
    return Manifest(str(version), dp_instance, templates, text, origin)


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
        """Every published Platform Version and the commit its tag names, oldest first. A release
        tag names a release, never a candidate."""
        if self._published is None:
            found = {}
            for name, sha in self.refs().items():
                version = name.removeprefix(TAG_PREFIX)
                if (
                    name.startswith(TAG_PREFIX)
                    and VERSION.fullmatch(version)
                    and candidate_number(version) is None
                ):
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
        """Every published manifest's raw JSON, newest first, read once per command."""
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
        return unread(self.document(version))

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
