"""The instance folder and `.dp-instance/`, which holds the repository map, `repositories.json`.

The initial deployment writes the map, and `dp-instance setup` writes it again: the Platform
Instance Key and each Component Repository's template, remote and path. A Managed Repository
isn't in it, since no command works in its checkout. Every other command finds the map from the
current folder or one above it, and checks it against the checkouts before doing anything else.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .manifest import VERSION, Manifest
from .outcome import Stop, failed

STATE_FOLDER = ".dp-instance"
MAP_FILE = Path(STATE_FOLDER, "repositories.json")
SOURCE_RECORD = Path(".dp-template/template-source.json")
# Where a template's release commit holds its Template Version, on one line; an upgrade copies
# it into the repository.
TEMPLATE_VERSION_FILE = Path(".dp-template/version")
TEMPLATE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
# The `template-source.json` and `outputs aggregate` schemas this dp-instance reads.
SOURCE_SCHEMAS = (1,)
AGGREGATE_SCHEMAS = (3, 4)
# The Client Infrastructure Repository's template.
INFRASTRUCTURE = "data-platform-infrastructure"
# The instance's list of its components, in the Client Infrastructure Repository.
COMPONENTS = "config/infrastructure/components.json"
# The map's schema this dp-instance reads and writes.
MAP_SCHEMA = 2
# An SSH host alias address an older release's record may hold; the group is the repository path.
ALIASED = re.compile(r"git@(?!github\.com:)[A-Za-z0-9][A-Za-z0-9.-]*:(.+)")


def plain_address(url: str) -> str:
    """A record's template address as its plain GitHub address.

    A record an older release wrote may name the instance's SSH host alias, `git@<alias>:<path>`.
    It is read as `https://github.com/<path>`, which template access sends through the instance's
    key.
    """
    match = ALIASED.fullmatch(url)
    return f"https://github.com/{match.group(1)}" if match else url


@dataclass(frozen=True)
class SourceRecord:
    """A Component Repository's `.dp-template/template-source.json`: the template commit it
    holds and the Platform Version the `upgrade` or `repo init` that wrote it named, if any."""

    template: str
    repository: str
    # Its template's plain GitHub address (`plain_address`).
    clone_url: str
    channel: str
    # Held only by a record an older release wrote; `status` shows it.
    version: str | None
    commit: str
    platform_version: str | None = None

    @classmethod
    def read(cls, checkout: Path, revision: str | None = None) -> SourceRecord | None:
        """The record in the checkout, or at ``revision`` of its repository."""
        path = checkout / SOURCE_RECORD
        if revision is not None:
            text = gitops.show(checkout, revision, SOURCE_RECORD.as_posix())
        elif path.is_file():
            text = path.read_text(encoding="utf-8")
        else:
            text = None
        if text is None:
            return None
        try:
            data = json.loads(text)
            schema = data.get("schema_version", 1)
            if isinstance(schema, int) and schema not in SOURCE_SCHEMAS:
                raise failed(
                    f"{path} is at schema version {schema}, which this dp-instance doesn't read. Run "
                    "`dp-instance self update`."
                )
            platform_version = data.get("platform_version")
            if platform_version is not None and (
                not isinstance(platform_version, str) or VERSION.fullmatch(platform_version) is None
            ):
                raise ValueError
            return cls(
                data["template_repository_key"],
                data["repository"],
                plain_address(data["clone_url"]),
                data["channel"],
                data.get("version"),
                data["commit"],
                platform_version,
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            raise failed(f"{path} isn't a template source record dp-instance reads.") from None

    @property
    def release_url(self) -> str:
        """The clone URL of the template's release repository."""
        if self.repository.endswith(gitops.DEVELOPMENT_SUFFIX):
            return gitops.counterpart_url(self.clone_url, development=False)
        return self.clone_url

    @property
    def development_url(self) -> str:
        if self.repository.endswith(gitops.DEVELOPMENT_SUFFIX):
            return self.clone_url
        return gitops.counterpart_url(self.clone_url, development=True)

    def describe(self) -> str:
        at = f"Template Version {self.version}" if self.version else f"commit {self.commit[:12]}"
        platform = f", Platform {self.platform_version}" if self.platform_version else ""
        return f"{self.repository} {at}{platform}"


def listed_components(copies: Mapping[str, Path]) -> frozenset[str]:
    """The keys of the instance's components, as `components.json` in ``copies`` lists them.

    A component it doesn't list isn't walked, whatever its release names.
    """
    copy = copies.get(INFRASTRUCTURE)
    path = copy / COMPONENTS if copy is not None else None
    try:
        members = json.loads(path.read_text(encoding="utf-8"))["components"] if path else None
    except (OSError, ValueError, KeyError, TypeError):
        members = None
    if not isinstance(members, dict):
        raise failed(
            f"{INFRASTRUCTURE}'s {COMPONENTS}, which lists the instance's components, can't be read; "
            "nothing has changed."
        )
    return frozenset(members)


def listed_release(manifest: Manifest, copies: Mapping[str, Path]) -> Manifest:
    """The release ``manifest`` narrowed to the components `components.json` lists.

    A listed component whose repository the map doesn't hold stops, since no walk would plan,
    apply or migrate it.
    """
    kept = manifest.listed(listed_components(copies))
    unmapped = [
        component.key
        for repository in kept.order
        if repository.key not in copies
        for component in repository.components
    ]
    if unmapped:
        # Whether it's on GitHub isn't looked up: what this says is true either way.
        one = len(unmapped) == 1
        whose, it, was = (
            ("'s repository isn't", "it's", "it isn't, it was")
            if one
            else ("'s repositories aren't", "they're", "they aren't, they were")
        )
        raise failed(
            f"{' and '.join(unmapped)}{whose} in this workspace. If {it} on GitHub, run git pull in "
            f"the Infrastructure checkout, then dp-instance setup. If {was} added from another "
            "workspace: apply from there, or revert the entry."
        )
    return kept


def template_version(checkout: Path) -> str | None:
    """The Template Version the checkout's `TEMPLATE_VERSION_FILE` holds, or None.

    A repository on a development commit has no such file.
    """
    try:
        found = (checkout / TEMPLATE_VERSION_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return found if TEMPLATE_VERSION.fullmatch(found) else None


@dataclass(frozen=True)
class Mapped:
    """One mapped Component Repository, by its template key."""

    path: Path
    stored: str
    remote: str
    template: str

    @property
    def name(self) -> str:
        return self.template

    def describe(self) -> dict:
        return {"template": self.template, "remote": self.remote, "path": self.stored}


def check_aggregate(aggregate: dict, command: str) -> dict:
    """An `outputs aggregate`, checked to be at a schema this dp-instance reads."""
    schema = aggregate.get("schema_version")
    if isinstance(schema, int) and schema not in AGGREGATE_SCHEMAS:
        raise failed(
            f"{command} outputs aggregate is at schema version {schema}, which this dp-instance "
            "doesn't read. Run `dp-instance self update`."
        )
    return aggregate


def stored_path(root: Path, path: Path) -> str:
    """How the map stores a path: relative inside the instance folder, absolute otherwise."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix() or "."
    except ValueError:
        return str(path.resolve())


def state_folder(root: Path) -> Path:
    """`.dp-instance/` in an instance folder, which belongs to dp-instance alone and ignores
    itself."""
    folder = root / STATE_FOLDER
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return folder


def map_path(root: Path) -> Path | None:
    """The folder's repository map, `.dp-instance/repositories.json`; None when it has none."""
    found = root / MAP_FILE
    return found if found.is_file() else None


def unmapped_infrastructure(start: Path) -> Path | None:
    """The Client Infrastructure Repository checkout ``start`` is in, or None.

    Template access reads it at a first deployment, before the instance is mapped.
    """
    checkout = next((item for item in (start, *start.parents) if (item / ".git").exists()), None)
    if checkout is None:
        return None
    try:
        record = SourceRecord.read(checkout)
    except Stop:
        return None
    return checkout if record is not None and record.template == INFRASTRUCTURE else None


@dataclass
class Instance:
    root: Path
    key: str
    repositories: list[Mapped]

    @property
    def state(self) -> Path:
        return state_folder(self.root)

    def own(self, kind: str, repository: str) -> Path:
        """A folder of dp-instance's own for one repository: `.dp-instance/<kind>/` and eight hex
        digits of its key's hash.

        The short name keeps it about as deep as the checkout, because Windows refuses a path over
        260 characters and a template's deepest file comes near that from the checkout itself.
        """
        return self.state / kind / hashlib.sha256(repository.encode()).hexdigest()[:8]

    @property
    def components(self) -> dict[str, Mapped]:
        return {item.template: item for item in self.repositories}

    @property
    def infrastructure(self) -> Mapped | None:
        """The Client Infrastructure Repository, when it's mapped."""
        return self.components.get(INFRASTRUCTURE)

    @staticmethod
    def locate(start: Path) -> Path | None:
        """The instance folder: ``start``, or the nearest folder above it, with a repository map."""
        return next(
            (folder for folder in (start.resolve(), *start.resolve().parents) if map_path(folder)),
            None,
        )

    @classmethod
    def find(cls, start: Path) -> Instance:
        """The instance whose map is in ``start`` or a folder above it."""
        root = cls.locate(start)
        if root is None:
            raise failed(
                f"No {MAP_FILE.as_posix()} here or in a folder above. Run setup in the instance folder."
            )
        return cls.load(root)

    @classmethod
    def load(cls, root: Path) -> Instance:
        path = map_path(root) or root / MAP_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            key = data["platform_instance_key"]
            entries = data["repositories"]
            if data.get("schema_version") != MAP_SCHEMA or not isinstance(entries, list):
                raise ValueError
            repositories = []
            for entry in entries:
                stored = entry["path"]
                place = Path(stored)
                repositories.append(
                    Mapped(
                        (place if place.is_absolute() else root / place).resolve(),
                        stored,
                        entry["remote"],
                        entry["template"],
                    )
                )
        except (OSError, ValueError, KeyError, TypeError):
            raise failed(
                f"{path} isn't a repository map dp-instance reads. Run `dp-instance setup`."
            ) from None
        return cls(root.resolve(), key, repositories)

    def save(self) -> Path:
        path = self.state / MAP_FILE.name
        document = {
            "schema_version": MAP_SCHEMA,
            "platform_instance_key": self.key,
            "repositories": [item.describe() for item in self.repositories],
        }
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        return path

    def check(self) -> None:
        """Stop unless every mapped repository is where the map says, with its remote."""
        problems = []
        for item in self.repositories:
            if not item.path.is_dir() or not gitops.is_checkout_root(item.path):
                problems.append(f"{item.stored} isn't a Git checkout")
                continue
            remote = gitops.origin(item.path)
            if remote is None or not gitops.same_repository(remote, item.remote):
                problems.append(
                    f"{item.stored}'s origin is {remote or 'missing'}, not {item.remote}"
                )
                continue
            record = SourceRecord.read(item.path)
            if record is None or record.template != item.template:
                problems.append(f"{item.stored} doesn't hold the {item.template} template")
        if problems:
            raise failed(
                "The repository map doesn't match the checkouts: "
                + "; ".join(problems)
                + ". Run `dp-instance setup`."
            )
