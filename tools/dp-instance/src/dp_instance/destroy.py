"""`dp-instance destroy`: remove what the platform made, newest first.

It takes steps, by `--step`, components, by `--component`, or the whole instance, by
`--instance`. A component's destroy is every step of it but its Foundation steps; the instance's
is every listed component's, those listed `enabled: false` and still registered among them.
Infrastructure's Foundation steps stay, since only the full teardown removes them.

It works in its own copies of `main`, as `apply` does, and refuses before planning anything while
an upgrade is merged in part or before the initial deployment has moved its Terraform state. It
refuses a component's destroy while another deployed component reads what it removes. It plans
each step's destroy, saving the plan, shows every destroy in one report with each step left
standing that reads what it destroys, and asks about them together, then again about each destroy
it can only plan in its turn; `--approve-destroys` answers for a person. Then it applies each
destroy in the same order (`walk.applying`) and, after a component's last step under `--component`
or `--instance`, deletes its record from the Component Outputs, which Infrastructure's never is. No
saved plan is left, however it ends.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from . import active, applied, listing, places, running, targets
from .components import Log
from .instance import INFRASTRUCTURE
from .outcome import USAGE, Result, Stop, failed
from .record import Record, now, runs_folder
from .sequence import Node
from .session import Session
from .walk import destroying
from .walk.applying import APPROVED_DESTROYS, Applying
from .walk.graph import graph
from .walk.planning import Planning, discard_left, discard_plans, end

COMMAND = "dp-instance destroy"


def _chosen(
    planning: Planning,
    steps: Sequence[Node],
    named: Sequence[str],
    keys: Sequence[str],
    whole: bool,
    owner: str,
) -> tuple[set[str], set[str]]:
    """The steps the destroy removes and the components it deregisters, never ``owner``,
    Infrastructure; a Foundation step or a component the instance doesn't list is refused."""
    if whole:
        every = {node.component for node in steps}
        return {node.id for node in steps if destroying.destroyable(node)}, every - {owner}
    held = {node.component for node in steps}
    for key in keys:
        if key in planning.off and key not in held:
            raise Stop(
                "failed",
                f"{key} is listed `enabled: false` and isn't registered: it is already destroyed.",
                reason=USAGE,
            )
        if key not in held:
            raise Stop(
                "failed",
                f"No component is named {key}. Name one components.json lists.",
                reason=USAGE,
            )
    ids = {node.id for node in steps if node.component in keys and destroying.destroyable(node)}
    for name in named:
        node = planning.node(name)
        if node.step.destroy == destroying.FOUNDATION:
            raise failed(f"{node.id} is the Foundation's; only the full teardown removes it.")
        ids.add(node.id)
    return ids, set(keys) - {owner}


def _reading(
    steps: Sequence[Node], ids: set[str], removed: set[str], deployed: set[str]
) -> dict[str, list[str]]:
    """Each deployed component outside ``removed`` that reads an output of one in it, which the
    steps ``ids`` destroy, with those outputs as `<component>/<name>`, in the platform's order."""
    component = {node.id: node.component for node in steps}
    found: dict[str, list[str]] = {}
    for reader, outputs in destroying.readers(steps, ids).items():
        key = component[reader]
        if key in removed or key not in deployed:
            continue
        for output in outputs:
            if output.partition("/")[0] in removed and output not in found.get(key, []):
                found.setdefault(key, []).append(output)
    return found


def _refuse_deployed_readers(
    steps: Sequence[Node],
    ids: set[str],
    keys: Sequence[str],
    deployed: set[str],
    optional: Mapping[str, frozenset[str]],
    command: str,
) -> None:
    """Refuse a component's destroy while another deployed component reads what it removes: the
    reader's next apply or destroy would fail. It names each reader and what it reads, and the
    destroy that takes every component depending on it too, as Terragrunt orders dependents."""
    named = set(keys)
    readers = _reading(steps, ids, named, deployed)
    if not readers:
        return
    dependents = dict(readers)
    while True:
        removed = named | set(dependents)
        widened = ids | {
            node.id for node in steps if node.component in removed and destroying.destroyable(node)
        }
        more = {
            key: outputs
            for key, outputs in _reading(steps, widened, removed, deployed).items()
            if key not in dependents
        }
        if not more:
            break
        dependents.update(more)

    def said(found: dict[str, list[str]]) -> str:
        return "; ".join(f"{key} reads {', '.join(outputs)}" for key, outputs in found.items())

    one = len(readers) == 1
    message = (
        f"{next(iter(readers))}, deployed, reads what this destroy removes: "
        f"{', '.join(next(iter(readers.values())))}."
        if one
        else f"Other deployed components read what this destroy removes: {said(readers)}."
    )
    indirect = {key: outputs for key, outputs in dependents.items() if key not in readers}
    if indirect:
        message += (
            f" Destroying {'it' if one else 'them'} removes what more read: {said(indirect)}."
        )
    together = " ".join([command, *(f"--component {key}" for key in dependents)])
    pronoun = "it" if len(dependents) == 1 else "them"
    message += f" Destroy {pronoun} first, or with it: `{together}`"
    if _run_without(steps, readers, optional):
        read = sorted(
            {output.partition("/")[0] for outputs in readers.values() for output in outputs}
        )
        message += (
            f", or list {' and '.join(read)} `enabled: false` in components.json, which "
            f"{'its' if len(read) == 1 else 'their'} readers run without"
        )
    raise failed(f"{message}. Nothing has changed.")


def _run_without(
    steps: Sequence[Node], readers: dict[str, list[str]], optional: Mapping[str, frozenset[str]]
) -> bool:
    """Whether every input through which ``readers`` read what the destroy removes is declared
    not required, from a component each declares an optional dependency on, so listing that
    component off, rather than destroying them, lets it go. ``optional`` holds each component's
    optional dependencies that can be listed off: never Infrastructure, nor one a component listed
    enabled requires. The engine refuses a required read through an optional dependency, so the
    check that each read isn't required only guards against a declaration it would refuse."""
    return all(
        not item.required and (item.output[0] or node.component) in optional[node.component]
        for node in steps
        if node.component in readers
        for item in node.step.inputs
        if item.output is not None
        and f"{item.output[0] or node.component}/{item.output[1]}" in readers[node.component]
    )


def destroy(
    session: Session, steps: Sequence[str], components: Sequence[str], whole: bool
) -> Result:
    instance, screen = session.instance, session.screen
    flags = (
        ["--instance"]
        if whole
        else [*(f"--step {name}" for name in steps), *(f"--component {key}" for key in components)]
    )
    command = " ".join([COMMAND, *flags])
    screen.reading("Reading the instance's repositories")
    commits, copies = session.mains()
    manifest, standing = targets.on_main(active.on_main(copies), session.releases)
    targets.refuse_older(session.releases, standing)
    record = Record.new(
        runs_folder(instance.state),
        "destroy",
        None,
        f"destroy: {' '.join(flags)}, {targets.title(manifest)}, main",
        manifest_origin=manifest.origin,
        command=command,
        main=commits,
        started_by={**session.operator, "at": now()},
    )
    session.name(record)
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    discard_left(runs_folder(instance.state))
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, copies, Log(record.log_path))
    # Infrastructure, which the Client Infrastructure Repository's owner is.
    owner = listing.read(INFRASTRUCTURE, copies[INFRASTRUCTURE]).owner.key
    deployed = applied.registered(outputs.taken())
    if owner not in deployed:
        raise failed(
            "The initial deployment hasn't moved the Terraform state into its account: run "
            "`dp-instance foundation apply` first. Nothing has changed."
        )
    runs_now = running.said(instance, session.releases, outputs, copies)
    screen.header(
        instance.key,
        runs_now,
        works_on=running.works_on("Destroying", manifest, runs_now),
        listed=targets.sources(manifest),
    )
    session.say_on_lock(runs_now)
    screen.run_record(session.relative(record.folder) + "/")
    screen.emit(
        {
            "event": "run",
            "run": record.id,
            "kind": "destroy",
            "goal": record.data["goal"],
            "main": commits,
        }
    )
    planning = Planning(session, record, manifest, copies, saving=True, outputs=outputs)
    try:
        places.tidy(instance)
        declarations = planning.declarations()
        every = planning.steps(declarations)
        ids, deregistering = _chosen(planning, every, steps, components, whole, owner)
        walked = destroying.graph(every, graph(every, planning.published()).edges, ids)
        planning.readers = destroying.readers(every, ids)
        record.data["readers"] = planning.readers
        if components:
            # Listing a component off is refused while one listed enabled requires it.
            needed = {owner}.union(
                *(
                    declared.required
                    for (_, key), declared in declarations.items()
                    if key not in planning.off
                )
            )
            optional = {
                key: frozenset(declared.dependencies) - declared.required - needed
                for (_, key), declared in declarations.items()
            }
            _refuse_deployed_readers(every, ids, components, deployed, optional, command)
        if session.options.approve_destroys:
            # Empty until the walk lets a destroy through, so the record says the flag was given.
            record.data[APPROVED_DESTROYS] = []
        record.save()
        planning.open()
        planned = planning.run(walked, renewing=True)
        ending = Applying(
            planning,
            walked,
            planned,
            command=command,
            auto_approve=session.options.approve_destroys,
            approve_destroys=session.options.approve_destroys,
            marking=False,
            deregistering=deregistering,
            destroying=True,
        ).walk()
    finally:
        discard_plans(record.folder)
    return end(planning, "destroy", ending, planned=False)
