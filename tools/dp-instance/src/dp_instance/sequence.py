"""The platform's steps in the manifest's order, read from each component's `steps --json`.

A step's full name is `repository/component/step`. The platform's graph (`walk.graph`) is built
over this order.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from . import declaration
from .manifest import Repository


@dataclass(frozen=True)
class Node:
    """One step of the platform, where the manifest's order puts it."""

    # `repository/component/step`.
    id: str
    repository: str
    component: str
    command: str
    step: declaration.Step
    # Components its component depends on only when configured to, where the configuration
    # switches that off: an input from one of them is absent.
    absent: frozenset[str] = frozenset()
    # Its place in the run's walk, from 1; 0 until a graph numbers it.
    place: int = field(default=0, compare=False)


def order(
    repositories: Sequence[Repository],
    declarations: Mapping[tuple[str, str], declaration.Declaration],
) -> tuple[Node, ...]:
    """Every declared step in the platform's order, switched-off steps included.

    The order is the manifest's order of repositories and of each one's components, then each
    component's own order of its steps.
    """
    return tuple(
        Node(
            f"{repository.key}/{component.key}/{step.name}",
            repository.key,
            component.key,
            declared.command,
            step,
            frozenset(key for key, enabled in declared.dependencies.items() if not enabled),
        )
        for repository in repositories
        for component in repository.components
        for declared in (declarations[(repository.key, component.key)],)
        for step in declared.steps
    )
