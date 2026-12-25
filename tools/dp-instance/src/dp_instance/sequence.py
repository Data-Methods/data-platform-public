"""The platform's steps in the run-time order, read from each component's `steps --json`.

A step's full name is `repository/component/step`. The platform's graph (`walk.graph`) is built
over this order.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from . import declaration
from .listing import Repository


@dataclass(frozen=True)
class Node:
    """One step of the platform, where the run-time order puts it."""

    # `repository/component/step`.
    id: str
    repository: str
    component: str
    command: str
    step: declaration.Step
    # Components its component depends on only when configured to, where the configuration
    # switches that off: an input from one of them is absent.
    absent: frozenset[str] = frozenset()
    # The role of the Managed Repository whose adoption state its apply publishes, so a pull
    # request it reports is that repository's Adoption PR.
    adoption: str | None = None
    # Whether the walk plans and applies its destroy instead of the step.
    destroy: bool = False
    # Whether that destroy is the Foundation's teardown, which alone destroys a Foundation step.
    foundation: bool = False
    # Its place in the run's walk, from 1; 0 until a graph numbers it.
    place: int = field(default=0, compare=False)

    @property
    def deploys(self) -> bool:
        """Whether the walk plans, saves and approves it as a deploy step: any step but a check,
        and a check whose destroy deletes something, such as the secret a person supplied."""
        return not self.step.check or (self.destroy and self.step.destroy == declaration.FUNCTION)

    @property
    def blocks(self) -> bool:
        """Whether it is a check that, when it doesn't pass, holds back what follows it: one that
        blocks, and in a destroy every check, since outside work not undone fails the destroys
        after it."""
        return self.step.check and (self.destroy or self.step.blocks)


def order(
    repositories: Sequence[Repository],
    declarations: Mapping[tuple[str, str], declaration.Declaration],
) -> tuple[Node, ...]:
    """Every declared step in the platform's order, switched-off steps included.

    The order is ``repositories``', as `walk.order` puts them, then each component's own order
    of its steps.
    """
    return tuple(
        Node(
            f"{repository.key}/{component.key}/{step.name}",
            repository.key,
            component.key,
            declared.command,
            step,
            frozenset(key for key, enabled in declared.dependencies.items() if not enabled),
            declared.adoption_steps.get(step.name),
        )
        for repository in repositories
        for component in repository.components
        for declared in (declarations[(repository.key, component.key)],)
        for step in declared.steps
    )
