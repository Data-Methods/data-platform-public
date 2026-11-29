"""Which of the platform's steps depend on which, from every component's `steps --json`.

It checks what no single component can: that every step a step depends on, or takes an output
from, exists and comes earlier in the platform's order, and that the component of each required
output is in the instance.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace

from ..outcome import failed
from ..sequence import Node


def numbered(nodes: Iterable[Node]) -> tuple[Node, ...]:
    """The steps of a run's walk, each with its place in it."""
    return tuple(replace(node, place=place) for place, node in enumerate(nodes, 1))


@dataclass(frozen=True)
class Graph:
    """The steps a plan plans, in the platform's order, and the steps each depends on."""

    nodes: tuple[Node, ...]
    edges: dict[str, tuple[str, ...]]

    def node(self, id: str) -> Node | None:
        return next((node for node in self.nodes if node.id == id), None)

    def depends_on(self, id: str) -> tuple[str, ...]:
        """The steps the step can't go before, in the platform's order.

        Nothing else holds it back.
        """
        return self.edges[id]

    def part(self, ids: Collection[str]) -> Graph:
        """The graph over the steps ``ids`` names alone; a step one of them depends on outside
        the part counts as done."""
        nodes = numbered(node for node in self.nodes if node.id in ids)
        edges = {
            node.id: tuple(needed for needed in self.edges[node.id] if needed in ids)
            for node in nodes
        }
        return Graph(nodes, edges)

    def dependents(self, id: str) -> tuple[str, ...]:
        """The steps that depend directly on the step, in the platform's order."""
        return tuple(node.id for node in self.nodes if id in self.edges[node.id])


def graph(steps: Sequence[Node], published: Collection[str] = ()) -> Graph:
    """The graph over ``steps``, in the platform's order, refusing a dependency it can't meet.

    ``published`` holds the outputs the platform has now, as `<component>/<name>`. A step the
    configuration switches off stays in the graph while one of its outputs is published, because
    its plan withdraws it; it depends on nothing, since none of its own code runs. A step that
    takes an output depends on the nearest earlier step that publishes it.
    """
    position = {node.id: index for index, node in enumerate(steps)}
    named = {(node.component, node.step.name): node for node in steps}
    components = {node.component for node in steps}
    publishers: dict[str, list[Node]] = {}
    for node in steps:
        for name in node.step.outputs:
            publishers.setdefault(f"{node.component}/{name}", []).append(node)

    def withdraws(node: Node, output: str) -> bool:
        """Whether a switched-off step still has its own ``output`` published."""
        component, _, name = output.partition("/")
        return (
            not node.step.enabled
            and component == node.component
            and name in node.step.outputs
            and output in published
        )

    needs: dict[str, list[Node]] = {}
    for node in steps:
        found = needs.setdefault(node.id, [])
        for name in node.step.depends_on:
            needed = named.get((node.component, name))
            if needed is None:
                raise failed(
                    f"{node.id} depends on {name}, which isn't a step of {node.component}."
                )
            if position[needed.id] >= position[node.id]:
                raise failed(
                    f"{node.id} depends on {name}, which isn't an earlier step of {node.component}."
                )
            if needed.step.check and not needed.step.blocks:
                raise failed(f"{node.id} depends on {name}, a check that doesn't block.")
            if needed.step.enabled:
                found.append(needed)
        for item in node.step.inputs:
            if item.output is None:
                continue
            component, name = item.output[0] or node.component, item.output[1]
            output = f"{component}/{name}"
            if component in node.absent:
                continue
            if component not in components:
                if item.required:
                    raise failed(
                        f"{node.id} requires {output}, and the instance has no component {component}."
                    )
                continue
            publishing = publishers.get(output)
            if not publishing:
                raise failed(f"{node.id} takes {output}, which no step of {component} publishes.")
            earlier = [other for other in publishing if position[other.id] < position[node.id]]
            if not earlier:
                raise failed(
                    f"{node.id} takes {output}, which {publishing[0].id} publishes: "
                    "it isn't earlier in the platform's order."
                )
            waited = [other for other in earlier if other.step.enabled or withdraws(other, output)]
            found.extend(waited[-1:])
    nodes = numbered(
        node
        for node in steps
        if node.step.enabled
        or any(withdraws(node, f"{node.component}/{name}") for name in node.step.outputs)
    )
    edges = {
        node.id: tuple(sorted({needed.id for needed in needs[node.id]}, key=position.__getitem__))
        if node.step.enabled
        else ()
        for node in nodes
    }
    return Graph(nodes, edges)
