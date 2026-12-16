"""Which steps a destroy removes, newest first, and the steps left standing that read them.

A step's destroy goes after the destroys of the steps that depend on it, the reverse of the
platform's order. A Foundation step is in no destroy but the Foundation's own, and a check only
when it has outside work to undo. A reader is a step left standing whose input takes an output a destroyed step
publishes, through a dependency that is on; `depends_on` only orders, so it names no reader.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace

from ..sequence import Node
from .graph import Graph, numbered

FOUNDATION = "foundation"


def destroyable(node: Node) -> bool:
    """Whether a destroy removes the step: not a Foundation step, nor a check with nothing to
    undo."""
    return node.step.destroy not in (None, FOUNDATION)


def graph(
    steps: Sequence[Node],
    edges: Mapping[str, tuple[str, ...]],
    ids: Collection[str],
    *,
    foundation: bool = False,
) -> Graph:
    """The destroys of the steps ``ids`` names, newest first, each after the destroys of the steps
    that depend on it by ``edges``, the platform's; with ``foundation``, the Foundation's
    teardown's."""
    chosen = [
        replace(node, destroy=True, foundation=foundation)
        for node in reversed(steps)
        if node.id in ids
    ]
    return Graph(
        numbered(chosen),
        {
            node.id: tuple(other.id for other in chosen if node.id in edges.get(other.id, ()))
            for node in chosen
        },
    )


def joined(first: Graph, then: Graph) -> Graph:
    """One walk of ``first``, then ``then``."""
    return Graph(numbered((*first.nodes, *then.nodes)), {**first.edges, **then.edges})


def readers(steps: Sequence[Node], ids: Collection[str]) -> dict[str, list[str]]:
    """Each step outside ``ids`` that reads an output a step in ``ids`` publishes, with those
    outputs as `<component>/<name>`, in the platform's order."""
    removed = {
        f"{node.component}/{name}" for node in steps if node.id in ids for name in node.step.outputs
    }
    found: dict[str, list[str]] = {}
    for node in steps:
        if node.id in ids:
            continue
        for item in node.step.inputs:
            if item.output is None:
                continue
            component = item.output[0] or node.component
            output = f"{component}/{item.output[1]}"
            if component not in node.absent and output in removed:
                found.setdefault(node.id, [])
                if output not in found[node.id]:
                    found[node.id].append(output)
    return found
