"""What the platform last applied, from its Component Outputs, beside what `main` holds.

A component's applied commit is the marker a walk records once it has applied the whole
component; a component no walk has applied has none. `checked` fails closed: anything that keeps
the outputs from being read whole stops the command, except the old registration of a retired
component, which no walk includes.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import gitops, listing
from .components import Cli, Log
from .instance import INFRASTRUCTURE, Instance, check_aggregate
from .listing import Repository
from .outcome import Stop, failed


def read(instance: Instance, folder: Path, log: Log | None = None) -> dict:
    """The instance's Component Outputs, read from ``folder``, the Client Infrastructure
    Repository's, by its owner, which every instance has."""
    command = listing.read(INFRASTRUCTURE, folder).owner.command
    found = Cli(command, folder, log or Log(None)).document("outputs", "aggregate")
    check_aggregate(found, command)
    key = (found.get("platform") or {}).get("key")
    if key != instance.key:
        raise failed(
            f"The Component Outputs {command} reads belong to {key or 'no Platform Instance'}, and the "
            f"map names {instance.key}; nothing has changed."
        )
    return found


@dataclass(frozen=True)
class Outputs:
    """One read of the Component Outputs, or the stop that kept them unread."""

    found: dict | None = None
    stop: Stop | None = None

    def taken(self) -> dict:
        """What was read, or the stop, raised."""
        if self.found is None:
            raise self.stop or failed("The Component Outputs weren't read.")
        return self.found


def attempt(instance: Instance, copies: Mapping[str, Path], log: Log | None = None) -> Outputs:
    """The Component Outputs, read once from the Client Infrastructure Repository's copy; never a
    stop, so a command can name what the platform runs before it checks anything."""
    if INFRASTRUCTURE not in copies:
        return Outputs(stop=failed("The map holds no Client Infrastructure Repository."))
    try:
        return Outputs(read(instance, copies[INFRASTRUCTURE], log))
    except Stop as stop:
        return Outputs(stop=stop)


def state(outputs: Outputs) -> dict[str, list[str | None]]:
    """What tells whether the platform changed since a plan: each component's applied commit and
    when its outputs were last published."""
    commits, _ = applied_commits(outputs.found or {})
    return {
        item["registration"]["component"]["key"]: [
            commits.get(item["registration"]["component"]["key"]),
            item.get("published_at"),
        ]
        for item in (outputs.found or {}).get("components") or []
        if isinstance(item, dict)
        and isinstance(((item.get("registration") or {}).get("component") or {}).get("key"), str)
    }


def published(found: dict) -> set[str]:
    """Each output the platform holds now, as `<component>/<name>`: the available exports only."""
    names = set()
    for item in found.get("components") or []:
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        key = (registration.get("component") or {}).get("key")
        exports = (item.get("outputs") or {}).get("exports") if isinstance(key, str) else None
        for name, exported in (exports or {}).items():
            if ((exported or {}).get("evidence") or {}).get("status") == "available":
                names.add(f"{key}/{name}")
    return names


def unlisted(
    found: dict, repositories: Collection[Repository], listed: Collection[str]
) -> list[str]:
    """Each component the mapped repositories hold that the Component Outputs record and ``listed``
    leaves out. A retired component isn't one, since no repository holds it.
    """
    named = {item.key for repository in repositories for item in repository.components}
    return sorted((registered(found) & named) - set(listed))


def registered(found: dict) -> set[str]:
    """Each component the Component Outputs record: one a walk has deployed."""
    return {
        key
        for item in found.get("components") or []
        if isinstance(item, dict)
        and isinstance(
            key := ((item.get("registration") or {}).get("component") or {}).get("key"), str
        )
    }


def refuse_unlisted(
    found: dict, repositories: Collection[Repository], listed: Collection[str]
) -> None:
    """Refuse a deployed component `config/infrastructure/components.json` leaves out, which
    must be listed enabled or not, so that no walk leaves it unmanaged."""
    for key in unlisted(found, repositories, listed):
        raise failed(
            f"{key} is deployed but components.json doesn't list it. List it with "
            '"enabled": false to destroy it, or true to keep it.'
        )


def problems(found: dict, included: set[str]) -> list[str]:
    """What keeps the Component Outputs from being read whole for the components ``included``."""
    found_problems = [
        item["message"] for item in found.get("warnings") or [] if item.get("component") in included
    ]
    enumeration = (found.get("enumeration") or {}).get("status", "complete")
    if enumeration != "complete":
        found_problems.append(f"its listing of the registered components is {enumeration}")
    return found_problems


def applied_commits(found: dict) -> tuple[dict[str, str | None], list[str]]:
    """Each registered component's applied commit, None for one no walk has applied, and what
    can't be read."""
    commits: dict[str, str | None] = {}
    unread: list[str] = []
    for item in found.get("components", []):
        if not isinstance(item, dict):
            continue
        key = ((item.get("registration") or {}).get("component") or {}).get("key")
        if not isinstance(key, str):
            unread.append("a registration that names no component")
            continue
        commit = (
            (item.get("applied") or {}).get("commit")
            if isinstance(item.get("applied"), dict)
            else None
        )
        if isinstance(commit, str) and gitops.COMMIT.fullmatch(commit):
            commits[key] = commit
        elif commit is not None:
            unread.append(f"{key}'s applied commit: {commit!r} isn't a commit")
        elif item.get("status") == "available" or item.get("reason") == "unpublished":
            commits[key] = None
        else:
            unread.append(f"{key}'s Component Outputs ({item.get('reason') or 'unavailable'})")
    return commits, unread


def unread(what: str, found: list[str]) -> Stop:
    return Stop(
        "failed",
        f"{what}: " + "; ".join(found) + ". Nothing has changed.",
        reason="outputs-unread",
        unread=found,
    )


def managed(found: dict) -> dict[str, str]:
    """Each Managed Repository the Component Outputs register, by its address, mapped to the
    component that maintains it."""
    addresses = {}
    for item in found.get("components") or []:
        if not isinstance(item, dict):
            continue
        key = ((item.get("registration") or {}).get("component") or {}).get("key")
        for repository in item.get("managed_repositories") or []:
            address = repository.get("url") if isinstance(repository, dict) else None
            if isinstance(key, str) and isinstance(address, str):
                addresses[address] = key
    return addresses


def maintained(address: str, found: dict) -> str | None:
    """The component that maintains the Managed Repository at ``address``, or None when none
    does."""
    return next(
        (key for url, key in managed(found).items() if gitops.same_repository(address, url)), None
    )


def separate(found: dict) -> None:
    """Stop when a component's registered repository is a Managed Repository, which must be a
    repository of its own."""
    for item in found.get("components") or []:
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        address = registration.get("repository")
        owner = maintained(address, found) if isinstance(address, str) else None
        if owner is not None:
            raise failed(
                f"{address} is registered as a component's repository, and it is the Managed "
                f"Repository {owner} maintains, a repository of its own; nothing has changed."
            )


def checked(outputs: Outputs, included: set[str]) -> tuple[dict, dict[str, str | None]]:
    """The Component Outputs, read whole for the components ``included``, and each component's
    applied commit; anything that can't be read stops the command.
    """
    found = outputs.taken()
    whole = problems(found, included)
    if whole:
        raise unread("The instance's Component Outputs can't be read whole", whole)
    separate(found)
    commits, missing = applied_commits(found)
    if missing:
        raise unread("What the platform last applied can't be read", missing)
    return found, commits


def template_of(instance: Instance, registration: dict) -> str | None:
    """The mapped repository a component's registration names, by its template key."""
    repository = registration.get("repository")
    return next(
        (
            name
            for name, mapped in instance.components.items()
            if isinstance(repository, str) and gitops.same_repository(mapped.remote, repository)
        ),
        None,
    )


def pending(
    instance: Instance, found: dict, applied: dict[str, str | None], commits: dict[str, str]
) -> list[str]:
    """Each registered component whose applied commit isn't `main`'s on GitHub, so `apply` is
    pending for it.
    """
    found_pending = []
    for item in found.get("components", []):
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        key = (registration.get("component") or {}).get("key")
        template = template_of(instance, registration)
        if isinstance(key, str) and template in commits and applied.get(key) != commits[template]:
            found_pending.append(key)
    return found_pending
