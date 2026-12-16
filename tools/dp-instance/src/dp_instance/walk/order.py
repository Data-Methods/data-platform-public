"""The run-time order: the instance's repositories and their components, from the declarations.

A component comes after every component it depends on, switched on or off, and every component
whose output one of its steps takes, so switching a feature or a component changes no order. A
repository comes after every repository whose components it reads. Within a repository its
owner, the first component its template manifest lists, comes first, since the repository's
upgrade runs as it. Among those ready together, the one more others need goes first, then by key.
This is the Command Center's rule for a candidate's check, copied, and both test it against the
same table.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..declaration import Declaration
from ..listing import Repository
from ..outcome import Stop

# The stop reason for components that can't be ordered.
ORDER = "order"


def needs(key: str, declared: Declaration) -> set[str]:
    """The components a component depends on or takes an output of, less itself."""
    found = set(declared.dependencies)
    for step in declared.steps:
        for item in step.inputs:
            taken = item.output
            if taken is not None and taken[0] is not None:
                found.add(taken[0])
    found.discard(key)
    return found


def _dependents(graph: Mapping[str, set[str]]) -> dict[str, int]:
    """How many nodes need each node, directly or through others."""
    needed_by: dict[str, set[str]] = {node: set() for node in graph}
    for node, wanted in graph.items():
        for need in wanted:
            needed_by[need].add(node)
    counts = {}
    for node in graph:
        seen: set[str] = set()
        pending = [node]
        while pending:
            for dependent in needed_by[pending.pop()] - seen:
                seen.add(dependent)
                pending.append(dependent)
        counts[node] = len(seen)
    return counts


def _sorted(graph: Mapping[str, set[str]]) -> list[str]:
    """Each node after the nodes it needs: among those ready together, the one more nodes need
    first, then by name. A cycle stops, naming the nodes left."""
    dependents = _dependents(graph)
    remaining = {node: set(wanted) for node, wanted in graph.items()}
    result = []
    while remaining:
        ready = sorted(
            (node for node, wanted in remaining.items() if not wanted),
            key=lambda node: (-dependents[node], node),
        )
        if not ready:
            left = sorted(remaining)
            raise Stop(
                "failed",
                f"{', '.join(left[:-1])} and {left[-1]} read each other's outputs, so they can't "
                "be ordered. Nothing has changed.",
                reason=ORDER,
            )
        node = ready[0]
        result.append(node)
        del remaining[node]
        for wanted in remaining.values():
            wanted.discard(node)
    return result


def ordered(
    repositories: Sequence[Repository],
    declarations: Mapping[tuple[str, str], Declaration],
) -> tuple[Repository, ...]:
    """The repositories, and each one's components, in the run-time order."""
    template_of = {
        item.key: repository.key for repository in repositories for item in repository.components
    }
    wanted = {
        key: {need for need in needs(key, declarations[(template, key)]) if need in template_of}
        for key, template in template_of.items()
    }
    between: dict[str, set[str]] = {repository.key: set() for repository in repositories}
    for key, found in wanted.items():
        between[template_of[key]].update(
            template_of[need] for need in found if template_of[need] != template_of[key]
        )
    by_key = {repository.key: repository for repository in repositories}
    result = []
    for template in _sorted(between):
        repository = by_key[template]
        local = {
            item.key: {need for need in wanted[item.key] if template_of[need] == template}
            for item in repository.components
        }
        owner = repository.owner.key
        if local[owner]:
            raise Stop(
                "failed",
                f"{owner} owns {template} but reads {', '.join(sorted(local[owner]))} in it; a "
                "repository's owner reads nothing from its own repository. Nothing has changed.",
                reason=ORDER,
            )
        commands = {item.key: item for item in repository.components}
        keys = [owner, *(key for key in _sorted(local) if key != owner)]
        result.append(Repository(template, tuple(commands[key] for key in keys)))
    return tuple(result)
