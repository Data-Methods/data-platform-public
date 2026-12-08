"""`plan --component`, `apply --component` and `apply --step`: one component's steps, or one
step, alone.

Its steps come from the platform's whole graph, cut to them (`Graph.part`): a step of another
component counts as done, so each of its steps reads what the others have published, and one
whose input isn't published stops as in any run. A component it reads from whose applied commit
isn't `main`'s is named before the walk, and isn't planned. An apply of one step records no
applied commit, so its component stays merged and not applied.

Once an apply has walked, each of the component's outputs whose value or status changed leaves
the components that read it behind. The apply ends naming them. Those nothing else shows as
pending, each at its repository's `main`, are kept in the shared state's `behind.json` until
their own apply or a whole one. They are recorded before the walk applies anything, as behind
the component, so an apply that ends before its outputs are compared leaves them recorded.

An upgrade to another Platform Version is never applied by component or by step: an apply
refuses while a component's applied commit and its repository's `main` name different Platform
Versions. A plan of one component is never the Completion Check. Both cover every component.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path

from . import applied, running
from .instance import Instance
from .manifest import Manifest
from .outcome import USAGE, Stop
from .shared import Shared
from .walk.graph import Graph
from .walk.planning import no_step

# The stop reason for an apply of one component while an upgrade to another Platform Version is
# part applied.
OTHER_VERSION = "other-platform-version"


def said(names: Collection[str]) -> str:
    """Names as a sentence lists them: `a`, `a and b`, `a, b and c`."""
    *first, last = names
    return f"{', '.join(first)} and {last}" if first else last


def component_of(step: str) -> str:
    """The component a step's full name, `repository/component/step`, names."""
    parts = step.split("/")
    if len(parts) != 3:
        raise no_step(step)
    return parts[1]


def check_named(
    key: str,
    release: Manifest,
    copies: Mapping[str, Path],
    found: dict,
    step: str | None = None,
) -> None:
    """Refuse a key `components.json` doesn't list, and one the Component Outputs don't record,
    which a whole apply deploys first; each names the keys `--component` takes. ``release`` is
    the release narrowed to the components the list holds.

    With ``step``, the key is the step's component: one the list doesn't hold makes the name no
    step's, as `plan --step` says.
    """
    listed = [
        item.key
        for repository in release.order
        if repository.key in copies
        for item in repository.components
    ]
    deployed = applied.registered(found)
    takes = [name for name in listed if name in deployed]
    if key in takes:
        return
    if step is not None and key not in listed:
        raise no_step(step)
    why = (
        f"{key} isn't deployed yet: `dp-instance apply` deploys it"
        if key in listed
        else f"No component is named {key}"
    )
    if step is not None:
        raise Stop("failed", f"{why}. Nothing has changed.", reason=USAGE, components=takes)
    keys = f"--component takes {said(takes)}" if takes else "No component is deployed yet"
    raise Stop("failed", f"{why}. {keys}. Nothing has changed.", reason=USAGE, components=takes)


def refuse_other_version(
    instance: Instance,
    manifest: Manifest,
    found: dict,
    copies: Mapping[str, Path],
    mains: Mapping[str, str],
) -> None:
    """Refuse while a component's template source record names another Platform Version at its
    applied commit than at what is applied, ``mains``, the two compared whole, or none that can
    be read at its applied commit: an upgrade to a Platform Version applies every component, from
    `main`.

    A component applied at its `main` refuses nothing, so neither does a repository a fix
    release leaves at the Platform Version before it. Nor does a component no walk has applied,
    as at a first deployment.
    """
    versions = running.applied_versions(instance, manifest, found, copies, mains)
    order = [component.key for repository in manifest.order for component in repository.components]
    other: dict[str, list[str]] = {}
    unread = []
    for key in sorted(versions, key=order.index):
        version, at_main = versions[key]
        if version is None:
            unread.append(key)
        elif version != at_main:
            other.setdefault(version, []).append(key)
    if not other and not unread:
        return
    why = []
    if other:
        each = [f"{said(keys)} last applied Platform {at}" for at, keys in other.items()]
        why.append(f"main is on Platform {manifest.platform_version}, and {said(each)}.")
    if unread:
        why.append(f"The Platform Version {said(unread)} last applied can't be read.")
    then = "An upgrade to a Platform Version applies every component: run `dp-instance apply`."
    raise Stop(
        "failed",
        f"{' '.join(why)} {then} Nothing has changed.",
        reason=OTHER_VERSION,
        components=[*(key for keys in other.values() for key in keys), *unread],
    )


def steps(whole: Graph, key: str, step: str | None = None) -> Graph:
    """The component's steps alone, or with ``step`` that step alone; every other step counts as
    done."""
    if step is None:
        return whole.part({node.id for node in whole.nodes if node.component == key})
    if whole.node(step) is None:
        raise no_step(step)
    return whole.part({step})


def warnings(
    whole: Graph,
    part: Graph,
    key: str,
    commits: Mapping[str, str | None],
    mains: Mapping[str, str],
    recorded: Mapping[str, list[str]],
) -> list[str]:
    """A line for each way a component the steps of ``part``, the component's, read from isn't
    at `main`, in the platform's order: its applied commit isn't its repository's `main`, or the
    shared record, ``recorded``, holds it as behind an output. Those steps are planned against
    what it has published, not against what its `main` would publish."""
    read = {needed for node in part.nodes for needed in whole.depends_on(node.id)}
    upstream = {
        node.component: node.repository
        for node in whole.nodes
        if node.id in read and node.component != key
    }
    stale = []
    for other, repository in upstream.items():
        commit = commits.get(other)
        if commit != mains[repository]:
            stale.append(
                (other, f"applied at {commit[:7]}, behind main" if commit else "not applied yet")
            )
        if recorded.get(other):
            stale.append((other, f"behind {said(recorded[other])}"))
    return [
        f"{key} reads {other}, {how}; planned against what it has published."
        for other, how in stale
    ]


def exports(found: dict, key: str) -> dict[str, tuple[object, object]]:
    """Each output the component has published, by name: its value and its status."""
    for item in found.get("components") or []:
        registration = (item.get("registration") or {}) if isinstance(item, dict) else {}
        if (registration.get("component") or {}).get("key") == key:
            published = (item.get("outputs") or {}).get("exports") or {}
            return {
                name: (
                    (exported or {}).get("value"),
                    ((exported or {}).get("evidence") or {}).get("status"),
                )
                for name, exported in published.items()
            }
    return {}


def readers(
    whole: Graph, keys: Collection[str], changed: Collection[str] | None
) -> dict[str, list[str]]:
    """Each component but ``keys`` with a step whose input names one of their ``changed``
    outputs, each `<component>/<name>`, in the platform's order, with those outputs; or with
    None, each with a step that reads any of their outputs, with the components it reads."""
    found: dict[str, list[str]] = {}
    for node in whole.nodes:
        if node.component in keys:
            continue
        for item in node.step.inputs:
            if item.output is None:
                continue
            component, output = item.output
            if component is None or component not in keys or component in node.absent:
                continue
            if changed is not None and f"{component}/{output}" not in changed:
                continue
            names = found.setdefault(node.component, [])
            name = component if changed is None else f"{component}/{output}"
            if name not in names:
                names.append(name)
    return found


def behind(whole: Graph, keys: Collection[str], before: dict, after: dict) -> dict[str, list[str]]:
    """The components an apply of ``keys`` left behind: each that reads an output of one of them
    whose value or status isn't what it was before the walk."""
    changed = set()
    for key in keys:
        was, now = exports(before, key), exports(after, key)
        changed |= {
            f"{key}/{name}" for name in was.keys() | now.keys() if was.get(name) != now.get(name)
        }
    return readers(whole, keys, changed)


def unseen(
    whole: Graph,
    left: Mapping[str, list[str]],
    commits: Mapping[str, str | None],
    mains: Mapping[str, str],
) -> dict[str, list[str]]:
    """Those of the components left behind that nothing else shows: each whose applied commit
    is its repository's `main`, whichever repository it is in. Any other is listed as merged and
    not applied already."""
    repository = {node.component: node.repository for node in whole.nodes}
    return {
        other: names
        for other, names in left.items()
        if commits.get(other) == mains[repository[other]]
    }


def _settled(
    recorded: Mapping[str, list[str]], marked: Collection[str], left: Mapping[str, list[str]]
) -> dict[str, list[str]]:
    """The record after an apply: each component whose applied commit it recorded, ``marked``,
    is behind nothing, and each of ``left`` is behind its outputs."""
    now = {key: list(names) for key, names in recorded.items() if key not in marked}
    for key, names in left.items():
        now[key] = sorted({*now.get(key, ()), *names})
    return now


def settle(shared: Shared, marked: Collection[str], left: Mapping[str, list[str]]) -> None:
    """Bring the shared record of the components behind up to an apply. Nothing is read or
    written when the apply changed nothing of it."""
    if not marked and not left:
        return
    recorded = shared.behind()
    now = _settled(recorded, marked, left)
    if now != recorded:
        shared.record_behind(now)


class Readers:
    """The shared record of the components behind an apply of one component or one step, kept so
    that none is left behind unseen.

    Before the walk's first step applies, each other component at its `main` that reads any
    output of theirs is recorded as behind them. Once the walk is over and its outputs are
    compared with what they were, the record keeps only those that read an output that changed,
    by its name. An apply that ends before the comparison, however it ends, leaves the first
    record.
    """

    def __init__(
        self,
        shared: Shared,
        whole: Graph,
        keys: Collection[str],
        commits: Mapping[str, str | None],
        mains: Mapping[str, str],
    ):
        self.shared = shared
        self.whole = whole
        self.keys = list(keys)
        # The components applied, as a message names them.
        self.key = said(self.keys)
        self.commits = commits
        self.mains = mains
        # Whether a step's apply was let start, and the components recorded then.
        self.began = False
        self.recorded: list[str] = []
        # The record as it was before this apply's, and with it.
        self._was: dict[str, list[str]] | None = None
        self._now: dict[str, list[str]] = {}

    def record(self) -> None:
        """Record the component's readers as behind it, before its first step applies. A record
        that can't be written stops the walk there, nothing applied."""
        found = unseen(self.whole, readers(self.whole, self.keys, None), self.commits, self.mains)
        if found:
            try:
                was = self.shared.behind()
                now = _settled(was, (), found)
                self.shared.record_behind(now)
            except Stop as stop:
                raise Stop(
                    "failed",
                    f"{said(list(found))} couldn't be recorded as behind {self.key}, so nothing "
                    f"was applied: {stop.message}",
                ) from None
            self._was, self._now, self.recorded = was, now, list(found)
        self.began = True

    def keep(self, marked: Collection[str], left: Mapping[str, list[str]]) -> None:
        """Once the outputs are compared, keep of this apply's record only ``left``, the
        components behind an output that changed, and clear each component it ``marked``."""
        if self._was is None:
            settle(self.shared, marked, left)
            return
        now = _settled(self._was, marked, left)
        if now != self._now:
            self.shared.record_behind(now)
