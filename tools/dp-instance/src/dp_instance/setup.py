"""`dp-instance setup [--repository URL]`: clone what's missing, and map the instance's
Component Repositories.

The Membership List in the Client Infrastructure Repository names the instance's components and
the repository each is in (see `membership`), so setup starts from that repository: in a folder
without it, `--repository` names the address to clone. Setup recognises a Component Repository
by its template source record, in the current folder or at a path the map already holds, and
clones each listed one that isn't checked out here into a folder of its name. Clones keep
Windows' long paths on, since a template's deepest file comes near 260 characters from the
checkout itself. A Managed Repository is the data engineers' to check out, so setup leaves it
alone.

Setup writes the map, `.dp-instance/repositories.json`, and lists what it changes there; a map
that already matches what it found is left as it is. It never moves or deletes a repository.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

from . import gitops, places, shared, synced
from .instance import (
    COMPONENTS,
    INFRASTRUCTURE,
    MAP_FILE,
    Instance,
    Mapped,
    SourceRecord,
    map_path,
    stored_path,
)
from .membership import Membership
from .outcome import NO_CHANGES, Result, Stop, failed
from .screen import Screen, grouped

# What GitHub answers for a repository it doesn't hold, or one this sign-in can't read.
NOT_FOUND = re.compile(r"Repository not found|repository '[^']*' not found", re.IGNORECASE)
# Where setup reads the Membership List: `main` as GitHub holds it.
MAIN = "refs/remotes/origin/main"


@dataclass
class Found:
    root: Path
    components: dict[str, list[Path]] = field(default_factory=dict)
    others: list[Path] = field(default_factory=list)
    keys: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Compared:
    """How the checkouts compare with the repositories the instance lists."""

    # Listed but not checked out, since setup couldn't clone them.
    missing: list[str] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)
    unlisted: list[str] = field(default_factory=list)


def _json(path: Path) -> dict | None:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _candidates(root: Path, existing: Instance | None) -> list[Path]:
    paths = [
        child
        for child in sorted(root.iterdir())
        if child.is_dir() and not child.name.startswith(".")
    ]
    if existing is not None:
        paths += [item.path for item in existing.repositories]
    unique: dict[Path, Path] = {}
    for path in paths:
        unique.setdefault(path.resolve(), path)
    return [path for path in unique if gitops.is_checkout_root(path)]


def scan(root: Path, existing: Instance | None) -> Found:
    found = Found(root)
    for path in _candidates(root, existing):
        record = SourceRecord.read(path)
        if record is None:
            found.others.append(path)
            continue
        found.components.setdefault(record.template, []).append(path)
        for setup in sorted(path.glob("config/*/component_setup.json")):
            key = (_json(setup) or {}).get("platform_instance_key")
            if isinstance(key, str):
                found.keys.setdefault(key, []).append(
                    f"{path.name}/{setup.relative_to(path).as_posix()}"
                )
    return found


@dataclass
class Named:
    """The Component Repositories the instance has, as its list names them."""

    components: list[str]
    # The components the list names.
    keys: list[str]


def _listed(screen: Screen, found: Found) -> tuple[Named | None, str | None]:
    """The repositories the Membership List names on `main` as GitHub holds it and in the
    checkout, or None and why it can't be read. A checkout behind `main` is said, since its files
    are what a person reads."""
    paths = found.components.get(INFRASTRUCTURE) or []
    if len(paths) != 1:
        return None, "no single Client Infrastructure Repository to read it in"
    checkout = paths[0]
    with screen.busy("Fetching the Client Infrastructure Repository's main"):
        gitops.remote_git("fetch", "--quiet", "origin", cwd=checkout, answer=lambda _: True)
    revision = MAIN if places.fetched_before(checkout) else None
    if revision is not None and not gitops.reaches(checkout, "HEAD", MAIN):
        name = gitops.repository_name(gitops.origin(checkout) or str(checkout))
        screen.note(f"Your checkout of {name} is behind main; run {gitops.UPDATE_MAIN}.", "orange1")
    # The checkout's own list counts too: `component init` lists a joining component there first.
    held: list[str | None] = [None] if (checkout / COMPONENTS).is_file() else []
    if revision is not None and gitops.show(checkout, revision, COMPONENTS) is not None:
        held.append(revision)
    if not held:
        return None, f"the Client Infrastructure Repository holds no {COMPONENTS}"
    lists = [Membership.read(checkout, item) for item in held]
    repositories = sorted({url for item in lists for url in item.repositories})
    return Named(repositories, sorted({key for item in lists for key in item.members})), None


def clone(screen: Screen, root: Path, url: str) -> Path | None:
    """Clone a repository into a folder of its name; None when GitHub doesn't hold it, or this
    sign-in can't read it."""
    destination = root / gitops.repository_name(url)
    if destination.exists():
        raise failed(
            f"{destination} is there already and isn't a checkout of {url}: move it, then run setup again; "
            "nothing was written."
        )
    with screen.busy(f"Cloning {url}"):
        found = gitops.remote_git(
            "clone",
            "--quiet",
            "--config",
            "core.longpaths=true",
            url,
            str(destination),
            answer=lambda completed: NOT_FOUND.search(completed.stderr) is not None,
        )
    return destination if found.ok else None


def _clone_missing(screen: Screen, root: Path, named: Named, found: Found) -> list[str]:
    """Clone each listed repository that has no checkout here, and give back those cloned."""
    checkouts = [
        remote
        for path in [*(p for paths in found.components.values() for p in paths), *found.others]
        if (remote := gitops.origin(path)) is not None
    ]
    cloned = []
    for url in named.components:
        if any(gitops.same_repository(url, remote) for remote in checkouts):
            continue
        if any(
            gitops.repository_name(remote).casefold() == gitops.repository_name(url).casefold()
            for remote in checkouts
        ):
            continue  # on another remote, which the comparison reports
        if clone(screen, root, url) is not None:
            cloned.append(url)
    return cloned


def _check(
    named: list[str], checkouts: list[Mapped], compared: Compared
) -> tuple[dict[str, Mapped], list[Mapped]]:
    """Each named repository's checkout, by its URL, and the checkouts nothing names. Each named
    repository that is missing, or checked out from another remote, goes into ``compared``."""
    found = {}
    for url in named:
        match = next((item for item in checkouts if gitops.same_repository(url, item.remote)), None)
        if match is not None:
            found[url] = match
    loose = [item for item in checkouts if item not in found.values()]
    for url in named:
        if url in found:
            continue
        namesake = next(
            (
                item
                for item in loose
                if gitops.repository_name(item.remote).casefold()
                == gitops.repository_name(url).casefold()
            ),
            None,
        )
        if namesake is None:
            compared.missing.append(url)
            continue
        loose.remove(namesake)
        compared.wrong.append(
            f"{namesake.stored}'s origin is {namesake.remote}; the instance lists {url}"
        )
    return found, loose


def compare(named: Named, components: list[Mapped]) -> tuple[Compared, list[Mapped]]:
    """Compare the Component Repositories checked out here with those the instance names, and
    give back the checkouts it names. A checkout nothing names is noted and left out of the map,
    as a template's repository is once its components are destroyed and their entries deleted."""
    compared = Compared()
    found, unnamed = _check(named.components, components, compared)
    compared.unlisted = [
        f"{item.stored}: {item.remote} holds no component the instance lists, so it isn't mapped"
        for item in unnamed
    ]
    return compared, [item for item in components if item not in unnamed]


def _start_from(screen: Screen, root: Path, found: Found, repository: str) -> None:
    """Clone the Client Infrastructure Repository from ``repository`` into a folder without
    it."""
    paths = found.components.get(INFRASTRUCTURE) or []
    for path in paths:
        remote = gitops.origin(path)
        if remote is None or not gitops.same_repository(remote, repository):
            raise failed(
                f"{path.name}, the Client Infrastructure Repository here, is on {remote or 'no remote'}, not "
                f"{repository}; nothing was written."
            )
    if paths:
        return
    if clone(screen, root, repository) is None:
        raise failed(
            f"GitHub doesn't hold {repository}, or not for this sign-in: check the address with whoever "
            "asked for the work; nothing was written."
        )
    screen.labelled("Cloned:", repository)


def _existing(root: Path) -> Instance | None:
    """The repository map here, when there's one that loads."""
    if map_path(root) is None:
        return None
    try:
        return Instance.load(root)
    except Stop:
        return None


def _problems(found: Found, existing: Instance | None) -> tuple[str | None, list[str]]:
    """The instance's key, and what stops the checkouts here being mapped."""
    problems: list[str] = []
    for path in [*(p for paths in found.components.values() for p in paths), *found.others]:
        provider = synced.provider(path)
        if provider is not None:
            problems.append(
                f"{path} is in a folder {provider} syncs; move it out, then map it again"
            )
    for template, paths in sorted(found.components.items()):
        if len(paths) > 1:
            problems.append(
                f"{template} is checked out twice: {', '.join(str(path) for path in paths)}"
            )
    if INFRASTRUCTURE not in found.components:
        problems.append(
            "the Client Infrastructure Repository isn't here: setup --repository clones it into this "
            "folder, since setup reads the instance's list of its repositories through it"
        )
    keys = sorted(found.keys)
    if len(keys) > 1:
        problems.append(
            "the Component Repositories name different Platform Instance Keys: " + ", ".join(keys)
        )
    key = keys[0] if keys else (existing.key if existing else None)
    if key is None and not problems:
        problems.append("no Component Repository here names its Platform Instance Key")
    return key, problems


def _mapped(root: Path, found: Found, problems: list[str]) -> list[Mapped]:
    """Each component's checkout, as the map holds it; one with no origin goes into
    ``problems``."""
    repositories: list[Mapped] = []
    for template, paths in sorted(found.components.items()):
        remote = gitops.origin(paths[0])
        if remote is None:
            problems.append(f"{paths[0]} has no origin remote")
            continue
        repositories.append(
            Mapped(paths[0].resolve(), stored_path(root, paths[0]), remote, template=template)
        )
    return repositories


def _incomplete(root: Path, named: Named, found: Found) -> list[str]:
    """A problem for each checkout of a listed repository that a clone left part way."""
    problems = []
    for path in [*(p for paths in found.components.values() for p in paths), *found.others]:
        remote = gitops.origin(path)
        if remote is None or not any(
            gitops.same_repository(url, remote) for url in named.components
        ):
            continue
        reason = gitops.incomplete(path)
        if reason is not None:
            problems.append(
                f"{stored_path(root, path)}, the checkout of {remote}, {reason}, as a clone that "
                "stopped part way leaves it: remove it, then run setup again, which clones it afresh"
            )
    return problems


@dataclass
class Survey:
    """What setup found: the checkouts, against the repositories the instance lists."""

    key: str | None
    repositories: list[Mapped]
    cloned: list[str]
    named: Named | None
    # Why the Membership List can't be read, when it can't.
    unread: str | None
    compared: Compared
    problems: list[str]

    @property
    def blocked(self) -> bool:
        """Whether anything stops the map being written."""
        return bool(self.problems or self.compared.missing or self.compared.wrong)

    def detail(self) -> dict:
        """What setup found, as its result names it."""
        return {
            "instance": self.key,
            "repositories": [item.describe() for item in self.repositories],
            "cloned": self.cloned,
            "missing": self.compared.missing,
            "wrong_remote": self.compared.wrong,
            "not_listed": self.compared.unlisted,
            "problems": self.problems,
            "components_list": self.unread,
        }


def _show(screen: Screen, survey: Survey) -> None:
    """Each checkout setup found, by its template, with its folder and its repository; then each
    repository it cloned or couldn't, each problem and the components listed."""
    screen.section(
        "Repositories:",
        grouped(
            (item.template, fact)
            for item in survey.repositories
            for fact in (f"Folder: {item.stored}", f"Repository: {item.remote}")
        ),
    )
    for url in survey.cloned:
        screen.labelled("Cloned:", url)
    for url in survey.compared.missing:
        screen.labelled(
            "Missing:",
            f"{url}: GitHub doesn't hold it, or this sign-in can't read it; git clone {url} in this "
            "folder once it can, then run setup again",
            "bold red",
        )
    for line in survey.compared.wrong:
        screen.labelled("Wrong Remote:", line, "bold red")
    for line in survey.compared.unlisted:
        screen.labelled("Not Listed:", line)
    for line in survey.problems:
        screen.labelled("Problem:", line, "bold red")
    if survey.named is not None:
        screen.section(
            f"Components ({COMPONENTS}):", [Text(f"- {key}") for key in survey.named.keys]
        )
    else:
        screen.labelled("Components:", f"not compared: {survey.unread}")


def _refusal(survey: Survey, found: Found) -> Stop:
    """The refusal to write the map while anything blocks it, naming what fixes it."""
    start = (
        " To clone the instance's repositories into this folder, run `dp-instance setup "
        "--repository <Client Infrastructure Repository URL>`."
        if INFRASTRUCTURE not in found.components
        else ""
    )
    return Stop(
        "failed",
        f"Setup found problems to fix first; nothing was written.{start}",
        **survey.detail(),
    )


def _changes(existing: Instance | None, key: str, repositories: list[Mapped]) -> list[str]:
    """What writing the map setup found changes in the map here, a line each: `+` an entry added,
    `-` one removed, `~` one changed. Every entry of the map counts, as a hand edit can map one
    template twice."""
    lines = []
    if existing is not None and existing.key != key:
        lines.append(f"~ Platform Instance Key {existing.key} → {key}")
    before: dict[str, list[Mapped]] = {}
    for item in existing.repositories if existing is not None else []:
        before.setdefault(item.template, []).append(item)
    after = {item.template: item for item in repositories}
    for template in sorted(before.keys() | after.keys()):
        olds, new = before.get(template, []), after.get(template)
        if new is None:
            lines.append(f"- {template}")
        elif not olds:
            lines.append(f"+ {template} {new.stored}")
        elif len(olds) > 1:
            lines.append(f"~ {template} mapped {len(olds)} times → once at {new.stored}")
        else:
            old = olds[0]
            if old.stored != new.stored:
                lines.append(f"~ {template} {old.stored} → {new.stored}")
            if old.remote != new.remote:
                lines.append(f"~ {template} {old.remote} → {new.remote}")
    return lines


def _deployed(instance: Instance) -> bool:
    """Whether the instance is deployed: its configuration names its state account."""
    try:
        shared.location(instance)
    except Stop:
        return False
    return True


def setup(start: Path, screen: Screen, repository: str | None = None) -> Result:
    root = start.resolve()
    where = synced.provider(root)
    if where is not None:
        raise failed(
            f"{root} is in a folder {where} syncs, which rewrites files under Git and Terraform while "
            "they run."
        )
    screen.begin("the checkouts")
    existing = _existing(root)
    found = scan(root, existing)
    if repository is not None:
        _start_from(screen, root, found, repository)
        found = scan(root, existing)
    if not found.components:
        raise Stop(
            "failed",
            "No Component Repository is in this folder. Start from the instance's Client Infrastructure "
            "Repository: setup clones it here, then every other repository it lists.",
            folder=str(root),
        )
    named, unread = _listed(screen, found)
    cloned = _clone_missing(screen, root, named, found) if named is not None else []
    if cloned:
        found = scan(root, existing)
    key, problems = _problems(found, existing)
    repositories = _mapped(root, found, problems)
    screen.header(*([key] if key else []))
    compared = Compared()
    if named is not None:
        compared, repositories = compare(named, repositories)
        problems += _incomplete(root, named, found)
    survey = Survey(key, repositories, cloned, named, unread, compared, problems)
    _show(screen, survey)
    if survey.blocked or key is None:
        raise _refusal(survey, found)
    instance = Instance(root, key, repositories)
    changes = _changes(existing, key, repositories)
    if existing is not None and not changes:
        message = "The map is as it was; nothing written."
        screen.blank()
        screen.note(message)
    else:
        if map_path(root) is not None and existing is None:
            screen.blank()
            screen.note("The map here isn't one this dp-instance reads; setup writes it again.")
        screen.section("Changes to the map:", [Text(line) for line in changes])
        instance.save()
        message = f"Written: {MAP_FILE.as_posix()}"
        screen.blank()
        screen.note(message)
    if _deployed(instance):
        restores = (
            "`dp-instance template-access setup` restores this workstation's template keys from "
            "the vault."
        )
        screen.labelled("Next:", restores)
        message = f"{message} Next: {restores}"
    return Result("setup", NO_CHANGES, message, survey.detail())
