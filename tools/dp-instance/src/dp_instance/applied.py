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

from . import gitops
from .components import Cli, Log
from .instance import COMPONENTS, Instance, check_aggregate
from .manifest import Manifest
from .outcome import Stop, failed


def read(instance: Instance, manifest: Manifest, folder: Path, log: Log | None = None) -> dict:
    """The instance's Component Outputs, read from ``folder`` by the first repository's
    component, which every other depends on.
    """
    first = next((item for item in manifest.order if item.key in instance.components), None)
    if first is None:
        raise failed("The release names none of the instance's repositories.")
    command = first.owner.command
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


def attempt(
    instance: Instance, manifest: Manifest, copies: Mapping[str, Path], log: Log | None = None
) -> Outputs:
    """The Component Outputs, read once from the first repository's copy; never a stop, so a
    command can name what the platform runs before it checks anything."""
    first = next((item for item in manifest.order if item.key in copies), None)
    if first is None:
        return Outputs(stop=failed("The release names none of the instance's repositories."))
    try:
        return Outputs(read(instance, manifest, copies[first.key], log))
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


def unlisted(found: dict, release: Manifest, listed: Collection[str]) -> list[str]:
    """Each component the release names that the Component Outputs record and ``listed`` leaves
    out. A retired component isn't one, since no release names it.
    """
    named = {component.key for repository in release.order for component in repository.components}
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


def refuse_unlisted(found: dict, release: Manifest, listed: Collection[str]) -> None:
    """Stop while a deployed component is one `config/infrastructure/components.json` leaves out,
    since no walk would plan, apply or migrate it.
    """
    missing = unlisted(found, release, listed)
    if not missing:
        return
    names = ", ".join(missing)
    entries = "its entry" if len(missing) == 1 else "their entries"
    raise Stop(
        "failed",
        f"The instance's Component Outputs hold {names}, which {COMPONENTS} doesn't list, so nothing "
        f"would plan or apply {'it' if len(missing) == 1 else 'them'}: add {entries} there, which is "
        "also the way back when a change took an entry out; nothing has changed.",
        reason="unlisted",
        unlisted=missing,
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


def checked(outputs: Outputs, included: set[str]) -> tuple[dict, dict[str, str | None]]:
    """The Component Outputs, read whole for the components ``included``, and each component's
    applied commit; anything that can't be read stops the command.
    """
    found = outputs.taken()
    whole = problems(found, included)
    if whole:
        raise unread("The instance's Component Outputs can't be read whole", whole)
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
