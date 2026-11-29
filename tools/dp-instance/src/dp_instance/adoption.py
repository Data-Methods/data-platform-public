"""Each Managed Repository's Adoption PR as it is now, from the component that maintains it.

A component that maintains a Managed Repository answers `repo adoption --json`, which asks
GitHub alone and writes nothing; one that maintains none answers with wrong usage and is passed
over. People merge and release an Adoption PR on their own timing, outside any run, so its state
is read fresh each time. Every component is asked at once, from the commands the release's
manifest names, and no declaration is read, so an older release's code answers too.
"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

from . import gitops
from .components import Call, Cli, Log, built, each, usage
from .instance import Instance, listed_components
from .manifest import Manifest
from .membership import Membership
from .outcome import failed

# The `repo adoption --json` schemas this dp-instance reads.
SCHEMAS = (1,)
# Adoption PR states with work left: merge and release, or release once merged.
OUTSTANDING = ("open", "merged")
ADOPTION = ("repo", "adoption", "--json")


def _clis(
    instance: Instance,
    manifest: Manifest,
    places: dict[str, Path] | None,
    deployed: Collection[str] | None,
) -> list[Cli]:
    """The CLI of each mapped component the instance lists, in its Component Repository's
    checkout or the copy ``places`` names; only those ``deployed`` names, when it names any."""
    folders = {
        key: (places or {}).get(key, mapped.path) for key, mapped in instance.components.items()
    }
    return [
        Cli(component.command, folders[repository.key], Log(None))
        for repository in manifest.listed(listed_components(folders)).order
        if repository.key in folders
        for component in repository.components
        if deployed is None or component.key in deployed
    ]


def _document(found: dict, command: str) -> list:
    schema = found.get("schema_version")
    if isinstance(schema, int) and schema not in SCHEMAS:
        raise failed(
            f"{command} repo adoption is at schema version {schema}, which this dp-instance doesn't "
            "read. Run `dp-instance self update`."
        )
    items = found.get("managed_repositories")
    if schema not in SCHEMAS or not isinstance(items, list):
        raise failed(f"{command} repo adoption --json printed no document this dp-instance reads.")
    return items


def read(
    instance: Instance,
    manifest: Manifest,
    places: dict[str, Path] | None = None,
    deployed: Collection[str] | None = None,
) -> list[dict]:
    """Every Managed Repository's latest Adoption PR, read now from every component, in its
    Component Repository's checkout or the copy ``places`` names.

    ``deployed``, when given, names the components a walk has deployed: one that isn't has no
    Managed Repository yet, and may not answer before its upstream outputs are published.
    """
    clis = _clis(instance, manifest, places, deployed)
    if not clis:
        return []

    def found_in(cli: Cli, call: Call) -> list[dict]:
        if usage(call):
            return []
        document = cli.parsed(call, *ADOPTION)
        found = []
        for item in _document(document, cli.command):
            try:
                pull = item["pull_request"]
                if pull is not None:
                    found.append(
                        {
                            "repository": gitops.repository_name(item["url"]),
                            "managed_by": document["component"],
                            "url": pull["url"],
                            "state": pull["state"],
                        }
                    )
            except (AttributeError, KeyError, TypeError, ValueError):
                raise failed(
                    f"{cli.command} repo adoption --json printed no document this dp-instance reads."
                ) from None
        return found

    built(clis)
    calls = each(lambda cli: cli.run(*ADOPTION), clis)
    return [item for cli, call in zip(clis, calls, strict=True) for item in found_in(cli, call)]


def outstanding(found: list[dict]) -> list[dict]:
    """The Adoption PRs still to merge and release, or to release."""
    return [item for item in found if item.get("state") in OUTSTANDING]


def reported(instance: Instance, pull_requests: dict[str, str | None]) -> list[dict]:
    """Each Adoption PR a run's steps reported and left open, in the last state a step reported.

    Any pull request in a Managed Repository the Membership List names counts as its Adoption
    PR, whichever component maintains it.
    """
    infrastructure = instance.infrastructure
    if infrastructure is None or not pull_requests:
        return []
    managed = Membership.read(infrastructure.path).managed
    found = []
    for url, state in pull_requests.items():
        repository = gitops.pull_request_repository(url)
        address = next(
            (item for item in managed if repository and gitops.same_repository(item, repository)),
            None,
        )
        if address is not None and state != "closed":
            found.append(
                {
                    "repository": gitops.repository_name(address),
                    "managed_by": managed[address],
                    "url": url,
                    "state": state,
                }
            )
    return found


def left(item: dict) -> str:
    """What's left of an Adoption PR: its merge and release, or its release once it's merged."""
    return "release" if item.get("state") == "merged" else "merge and release"
