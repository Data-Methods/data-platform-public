"""`dp-instance foundation init|plan|apply`: a new Platform Instance's Foundation, what its
Terraform state account needs and the work done once for the whole instance.

`init` takes the instance's own repository on GitHub, which must be empty, or kept by a teardown
with a `main` that names this instance, its address and the template, at the target's Platform
Version or an older one (`new_checkout.refuse_unkept`). It gets the Infrastructure template into a
new checkout named after that repository (see `new_checkout`), sets the repository as its `origin`,
copies the template's sample configuration into each empty folder of its `config/` with the
repository's address, commits that as the baseline on `main`, so the instance's own configuration
is the commits after it, and writes the repository map. On a kept repository the baseline is one
commit on top of its `main`, which keeps its `config/`. Then it stops for you to write and commit
the configuration; `apply` deploys only what is committed. A run that fails removes the checkout it
made and writes no map, so `init` can run again. Its run record keeps the release's manifest.

`plan` first runs Infrastructure's preflight from that checkout, and plans nothing when it doesn't
pass. `plan` and `apply` are dp-instance's walk over Infrastructure's steps, in that checkout, through
the step the component names as its initial deployment's end, which pushes `main`: the steps
before the move keep local state, `state-move` moves it into its account, and the steps after it
use that account. They show what `dp-instance plan` and `apply` show: the plan's report, each
step's plan in a file of its own, one question, then each step as it applies, a step deferred
behind the move planned in its turn and covered by the opening yes unless it destroys or
replaces. A check that blocks and didn't pass stops the walk; at a terminal `r` runs it again
once its work is done. Run again once the state has moved, the walk takes only the steps after
the move. However the apply ends, no saved plan is left.

`destroy` is the mirror of `apply`, in the same checkout. While the state is in its account it
holds the run lock and refuses, naming what is left, unless the Component Outputs record no
component but Infrastructure and no Infrastructure step outside the Foundation that still
publishes an output: `dp-instance destroy --instance` removes those first. Then it destroys the
Foundation's steps after the move, newest first, while their state is still in its account: the
repository's rulesets go, and the repository is forgotten and stays on GitHub. Its opening report
also plans each step before the move from the state in its account, only to show it, so one
question covers the whole teardown. Then it applies the destroy of `state-move`, which moves the
state and Infrastructure's record back into the checkout, and lets the lock go, since it lives in
the account the teardown removes. Then it destroys each step before the move, newest first, as
`dp-instance destroy` does, the Key Vaults' purge included: each plans again, and the opening yes
covers it only where that plan matches the one shown. Run again after a stop, it takes up where it
stopped.

Each keeps a run record in `.dp-instance/runs/` of the folder that holds the checkout. Once the
component says the state is in its account, the walk creates the instance's shared state there
and takes the run lock, which lives in it. Once the Foundation is deployed, the apply
keeps this workstation's template keys in the Platform Infrastructure Key Vault.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from contextlib import ExitStack
from pathlib import Path

from . import (
    active,
    applied,
    gitops,
    membership,
    new_checkout,
    running,
    synced,
    targets,
    template_access,
)
from .components import Log
from .declaration import Declaration
from .declaration import InitialDeployment as InitialDeploymentDeclared
from .instance import (
    INFRASTRUCTURE,
    Instance,
    Mapped,
    state_folder,
    stored_path,
    unmapped_infrastructure,
)
from .outcome import NO_CHANGES, Result, Stop, ended_by, failed, naming
from .preflight import Check, Preflights, preflights_passed
from .record import Record, runs_folder
from .screen import Block, Screen
from .sequence import Node, order
from .session import Options, Session, releases_of
from .shared import Location, Shared
from .walk import destroying
from .walk.applying import (
    APPLIED,
    APPROVED_DESTROYS,
    NOTHING_APPLIED,
    Applied,
    Applying,
    moved,
)
from .walk.graph import Graph, graph
from .walk.planning import Ending, Planning, discard_plans, end, planned_ending

# The component and command that declare the initial deployment.
COMPONENT = "infrastructure"
COMMAND = "dp-infrastructure"
# Infrastructure's configuration: the instance, its state account and the repository's address.
COMPONENT_SETUP = Path("config/infrastructure/component_setup.json")
# How long the state account has to answer the header's read, in seconds.
ANSWERS_WITHIN = 5
# The kinds of run this command keeps.
INIT = "foundation-init"
PLAN = "foundation-plan"
APPLY = "foundation-apply"
DESTROY = "foundation-destroy"
KINDS = {"plan": PLAN, "apply": APPLY, "destroy": DESTROY}
DOING = {"plan": "Planning", "apply": "Applying", "destroy": "Destroying"}
FINISHED = (
    "The Foundation is deployed, and main is on GitHub. `dp-instance apply` deploys the rest "
    "of the platform."
)
# What a stop once the state is back in the checkout says was done.
BACK_IN_CHECKOUT = (
    "The repository is forgotten and the Terraform state is back in the checkout, but no step "
    "before the move was destroyed"
)


# init -----------------------------------------------------------------------------------


def _instance_key(given: str | None) -> str:
    """The Platform Instance Key: the one given, else the one instance with a key for the
    Infrastructure template on this workstation."""
    if given:
        if not template_access.KEY.fullmatch(given):
            raise failed(
                f"{given!r} isn't a Platform Instance Key: lowercase letters, digits and single hyphens."
            )
        return given
    found = sorted(
        {
            instance
            for instance, template in template_access.key_folders()
            if template.removesuffix(template_access.DEVELOPMENT) == INFRASTRUCTURE
        }
    )
    if len(found) == 1:
        return found[0]
    if found:
        raise failed(
            f"This workstation holds keys for {INFRASTRUCTURE} of {len(found)} instances, "
            f"{', '.join(found)}: name one with --instance."
        )
    raise failed(f"This workstation has no instance's key for {INFRASTRUCTURE}; nothing was made.")


def _write_repository(checkout: Path, repository: str) -> None:
    """Name the repository in Infrastructure's `component_setup.json`, keeping the rest."""
    path = checkout / COMPONENT_SETUP
    try:
        setup = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        setup = None
    if not isinstance(setup, dict):
        raise failed(f"{COMPONENT_SETUP.as_posix()} in {checkout} isn't a JSON object.")
    setup["repository_url"] = repository
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(setup, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def init(
    screen: Screen,
    start: Path,
    to: str | None,
    key: str | None,
    repository: str,
) -> Result:
    root = start.resolve()
    where = synced.provider(root)
    if where is not None:
        raise failed(
            f"{root} is in a folder {where} syncs, which rewrites files under Git and Terraform while "
            "they run; nothing was made."
        )
    held = Instance.locate(root)
    if held is not None:
        raise failed(
            f"{held} holds an instance's repository map: foundation init starts a new instance, "
            "in a folder of its own; nothing was made."
        )
    if not membership.ADDRESS.fullmatch(repository):
        raise failed(
            f"{repository} isn't a repository address: https://<host>/<owner>/<name>; nothing was made."
        )
    destination = root / gitops.repository_name(repository)
    if destination.exists():
        raise failed(f"{destination} is here already; nothing was made.")
    instance = _instance_key(key)
    releases = releases_of(root)
    if to is None:
        # The newest version this dp-instance reads.
        to = next(
            (item for item in reversed(releases.published()) if releases.unread(item) is None),
            None,
        )
        if to is None:
            raise failed(
                "No published Platform Version has a manifest this dp-instance reads: name one, "
                "or a Candidate Manifest file, with --to; nothing was made."
            )
    manifest = targets.target(releases, to)
    found = new_checkout.source(manifest, INFRASTRUCTURE)
    release = targets.title(manifest)
    record = Record.new(
        runs_folder(state_folder(root)),
        INIT,
        None,
        f"foundation init: {release}, into {destination.name}",
        manifest_origin=manifest.origin,
        repository=repository,
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    screen.save_to(Log(record.log_path).write)
    screen.run_record(f"{record.folder.relative_to(root).as_posix()}/")
    screen.header(
        instance,
        running.NOT_APPLIED,
        works_on=f"Setting up the checkout, {targets.release(manifest)}",
        listed=targets.sources(manifest),
    )
    screen.begin("the checkout")
    try:
        with screen.busy(f"Reading {repository}"):
            kept_main = new_checkout.kept(repository)

        def check(fetched: Path) -> None:
            new_checkout.refuse_unkept(fetched, repository, instance, COMPONENT, found, url=True)

        new_checkout.make(screen, instance, found, destination, [], check if kept_main else None)
        with new_checkout.removed_on_failure(destination):
            if kept_main:
                new_checkout.on_kept(destination, repository)
            else:
                gitops.git("remote", "add", "origin", repository, cwd=destination)
                gitops.track_main(destination)
            new_checkout.sample(screen, destination, instance)
            _write_repository(destination, repository)
            if kept_main:
                what = "the template on the kept repository, its configuration kept"
                new_checkout.commit_kept(
                    destination, f"{release}: {what}", manifest.platform_version
                )
            else:
                what = "the template and its sample configuration"
                gitops.git("add", "--all", cwd=destination)
                gitops.git("commit", "--quiet", "-m", f"{release}: {what}", cwd=destination)
            baseline = gitops.head(destination)
            # Last, since `init` refuses a folder that holds a map, a failed run's included.
            mapped = Mapped(
                destination.resolve(), stored_path(root, destination), repository, INFRASTRUCTURE
            )
            Instance(root, instance, [mapped]).save()
        screen.labelled("Baseline:", f"main at {baseline[:12]}, {what}")
    except (Stop, KeyboardInterrupt, OSError) as error:
        record.cut(ended_by(error))
        raise
    message = (
        f"{destination.name} is set up at {release}, its baseline committed. Set each value of its "
        "config/ for this instance, as the template's deployment documents describe, and commit it."
    )
    record.complete(NO_CHANGES, message)
    screen.ending(NO_CHANGES, message)
    detail = {
        "instance": instance,
        "platform_version": manifest.platform_version,
        "commit": found.commit,
        "checkout": str(destination),
        "template": found.url,
        "origin": repository,
        "run": record.id,
    }
    return Result("foundation init", NO_CHANGES, message, detail)


# plan and apply ---------------------------------------------------------------------------


def _checkout(start: Path) -> tuple[Path, Path]:
    """The Infrastructure checkout, known by its template source record, and the instance
    folder: the map's checkout, else the one the current folder is in, else the one in a folder
    under it, whose parent is the instance folder."""
    root = Instance.locate(start)
    if root is not None:
        mapped = Instance.load(root).infrastructure
        if mapped is not None:
            return mapped.path, root
    here = start.resolve()
    found = unmapped_infrastructure(here)
    if found is not None:
        return found, found.parent
    children = [
        item
        for item in sorted(here.iterdir())
        if item.is_dir() and unmapped_infrastructure(item) == item
    ]
    if len(children) == 1:
        return children[0], here
    if children:
        raise failed(
            f"{here} holds {len(children)} {INFRASTRUCTURE} checkouts, "
            f"{', '.join(item.name for item in children)}: run the command in the one to deploy."
        )
    raise failed(
        f"No {INFRASTRUCTURE} checkout is here, in a folder above or in a folder under this one."
    )


def _setup(checkout: Path) -> dict:
    """Infrastructure's `component_setup.json`, when it's there to read."""
    try:
        found = json.loads((checkout / COMPONENT_SETUP).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _location(checkout: Path) -> Location:
    """The state account and the instance, as Infrastructure's `component_setup.json` names
    them: tenant and subscription in lowercase, as the other commands read them."""
    setup = _setup(checkout)
    try:
        return Location(
            setup["platform_instance_key"],
            setup["tenant_id"].lower(),
            setup["subscription_id"].lower(),
            setup["state"]["resource_group_name"],
            setup["state"]["storage_account_name"],
        )
    except KeyError as missing:
        raise failed(
            f"{COMPONENT_SETUP.as_posix()} names no {missing.args[0]}. Add it, then run the "
            "command again."
        ) from None


def _share(checkout: Path) -> None:
    """Create the instance's shared state, or stop naming the command that creates it."""
    shared = Shared.at(_location(checkout))
    try:
        shared.create()
        shared.ready()
    except Stop as stop:
        raise failed(
            naming(
                f"The Foundation's Terraform state is in its account. {stop.message}",
                shared.creation,
            )
        ) from None


class Foundation:
    """One `foundation plan` or `apply`: dp-instance's walk over Infrastructure's steps
    through the step its initial deployment ends at."""

    def __init__(self, session: Session, operation: str, checkout: Path):
        self.session = session
        self.screen = session.screen
        self.operation = operation
        self.checkout = checkout
        self.copies = {INFRASTRUCTURE: checkout}
        self.manifest, _ = targets.on_main(active.on_main(self.copies), session.releases)
        self.record = Record.new(
            runs_folder(session.instance.state),
            KINDS[operation],
            None,
            f"foundation {operation}: Infrastructure's steps through its initial deployment",
            manifest_origin=self.manifest.origin,
            command=f"dp-instance foundation {operation}",
            checkout=str(checkout),
        )
        self.record.manifest_path.write_text(self.manifest.text, encoding="utf-8")
        # The run lock, from the moment the state is in its account.
        self.held = ExitStack()
        self.locked = False
        self.move = ""

    def lock(self) -> None:
        """Take the run lock, which lives in the state account, once."""
        if not self.locked:
            self.held.enter_context(self.session.locked(f"foundation {self.operation}"))
            self.session.name(self.record)
            self.locked = True

    def run(self) -> Result:
        self.screen.run_record(self.session.relative(self.record.folder) + "/")
        self.screen.emit(
            {
                "event": "run",
                "run": self.record.id,
                "kind": self.record.kind,
                "goal": self.record.data["goal"],
            }
        )
        try:
            with self.held:
                return self.walk()
        except (Stop, KeyboardInterrupt, OSError) as error:
            if isinstance(error, Stop):
                # A stop before the header's read still has one above its message.
                self.header(running.UNKNOWN)
            self.record.cut(ended_by(error))
            raise
        finally:
            discard_plans(self.record.folder)

    def header(self, runs: str) -> None:
        """Show the command's opening, once."""
        works_on = running.works_on(f"{DOING[self.operation]} the Foundation", self.manifest, runs)
        self.screen.header(
            self.session.instance.key,
            runs,
            works_on=works_on,
            listed=targets.sources(self.manifest),
        )

    def runs(self) -> str:
        """What the platform runs: nothing before the state account exists, then what the
        Component Outputs in it say. The account is asked once, briefly, whether it answers, since
        reading the outputs of one that doesn't takes the component's own retries."""
        session = self.session
        try:
            found = Shared.at(_location(self.checkout))
        except Stop:
            # A configuration that names no state account yet.
            return running.NOT_APPLIED
        with self.screen.busy("Reading what the platform runs"):
            try:
                if not found.account_exists():
                    return running.NOT_APPLIED
                if not found.reachable(ANSWERS_WITHIN):
                    return running.UNKNOWN
            except Stop:
                return running.UNKNOWN
            outputs = applied.attempt(session.instance, self.copies)
            return running.said(session.instance, session.releases, outputs, self.copies)

    def walk(self) -> Result:
        if self.operation == "destroy":
            return self.teardown()
        if self.operation == "apply":
            self.header(self.runs())
        planning = Planning(
            self.session,
            self.record,
            self.manifest,
            self.copies,
            saving=self.operation == "apply",
            only=frozenset({COMPONENT}),
            published=set(),
        )
        declarations = planning.declarations()
        found = declarations.get((INFRASTRUCTURE, COMPONENT))
        initial = found.initial_deployment if found is not None else None
        if found is None or initial is None:
            raise failed(f"{COMMAND} declares no initial deployment.")
        if self.operation == "plan":
            # First, since it says what the header's read needs, such as a sign-in.
            passed = self.preflight(found)
            self.header(self.runs())
            if passed:
                self.screen.note(passed)
        self.move = initial.move
        moved = self.moved(planning, initial.move)
        if moved:
            _share(self.checkout)
            self.lock()
            # Once the state is in its account, the Component Outputs hold what is published.
            planning = Planning(
                self.session,
                self.record,
                self.manifest,
                self.copies,
                saving=self.operation == "apply",
                only=frozenset({COMPONENT}),
            )
        walked = self.steps(planning, declarations, initial, moved=moved)
        planning.open()
        opening = planning.run(walked, renewing=self.operation == "apply")
        planned = self.operation == "plan"
        if planned:
            planning.report(opening)
            ending = planned_ending(opening, planning.relative(self.record.log_path))
            ending.detail["handoffs"] = planning.files(opening)
        else:
            ending = Applying(
                planning,
                walked,
                opening,
                command="dp-instance foundation apply",
                auto_approve=self.session.options.auto_approve,
                finish=lambda: template_access.store(
                    self.screen, self.session.instance.root, self.session.instance.key
                ),
                marking=False,
                on_applied=self.applied,
            ).walk()
        # Before the move, a plan with nothing to change hasn't finished the deployment.
        finished = ending.status == NO_CHANGES and (moved or not planned)
        if finished:
            ending.message = FINISHED
        # Once the Foundation is deployed, its plan says so, as its apply does.
        return end(
            planning,
            f"foundation {self.operation}",
            ending,
            planned=planned and not finished,
        )

    def planning(
        self, *, published: set[str] | None = None, outputs: applied.Outputs | None = None
    ) -> Planning:
        """A walk over Infrastructure's steps in the checkout, its plans saved."""
        return Planning(
            self.session,
            self.record,
            self.manifest,
            self.copies,
            saving=True,
            only=frozenset({COMPONENT}),
            published=published,
            outputs=outputs,
        )

    def teardown(self) -> Result:
        """The Foundation's destroy: while the state is in its account, the Foundation's steps
        after the move, newest first, then the move back; then the destroy of each step before
        the move, newest first."""
        self.header(self.runs())
        planning = self.planning(published=set())
        declarations = planning.declarations()
        found = declarations.get((INFRASTRUCTURE, COMPONENT))
        initial = found.initial_deployment if found is not None else None
        if initial is None:
            raise failed(f"{COMMAND} declares no initial deployment.")
        nodes = order(planning.repositories, declarations)
        at = [node.step.name for node in nodes].index(initial.move)
        if self.moved(planning, initial.move):
            self.lock()
            outputs = applied.attempt(self.session.instance, self.copies, Log(self.record.log_path))
            _refuse_left(outputs.taken(), nodes)
            planning = self.planning(outputs=outputs)
            # The repository's steps, whose state is in the account; its checks undo nothing.
            after = {
                node.id
                for node in nodes[at + 1 :]
                if node.step.destroy == destroying.FOUNDATION and not node.step.check
            }
            ending, walked = self.destroy(
                planning, nodes, {nodes[at].id, *after}, ahead=_in_checkout(nodes[:at])
            )
            if ending.status != NO_CHANGES:
                return end(planning, "foundation destroy", ending, planned=False)
            before = ending.detail["applied"]
            approved, by_flag, continued = walked.approved, walked.by_flag, True
            # The lock lives in the state account, which the steps before the move remove.
            self.held.close()
            self.locked = False
            planning = self.planning(published=set())
        else:
            before = []
            approved, by_flag, continued = set(), set(), False
        # The move comes first again: it finishes a move back that stopped once the state was
        # here, and plans nothing otherwise.
        through = nodes[: at + 1]
        ending, _ = self.destroy(
            planning,
            through,
            _in_checkout(through),
            approved=approved,
            by_flag=by_flag,
            continued=continued,
        )
        ending.detail["applied"] = sorted({*before, *ending.detail["applied"]})
        if ending.status == NO_CHANGES:
            ending.message = (
                "The Foundation is destroyed. The Client Infrastructure Repository stays on "
                "GitHub with its content, forgotten: foundation init and apply take it up again."
            )
        return end(planning, "foundation destroy", ending, planned=False)

    def destroy(
        self,
        planning: Planning,
        steps: tuple[Node, ...],
        ids: set[str],
        *,
        ahead: Collection[str] = (),
        approved: Collection[str] = (),
        by_flag: Collection[str] = (),
        continued: bool = False,
    ) -> tuple[Ending, Applying]:
        """Plan the Foundation's destroy of the steps ``ids``, newest first, ask once and apply
        it, as `dp-instance destroy` does.

        The steps ``ahead`` are planned too, each alone and as things stand, only to be shown and
        asked about; the walk that destroys them later takes the ``approved`` decisions and
        those flagged by `--approve-destroys`, which cover a plan of its own only where it
        matches.
        """
        edges = graph(steps, set()).edges
        walking = destroying.graph(steps, edges, ids, foundation=True)
        # Each planned alone, since what they depend on is destroyed only after the move back.
        shown = destroying.graph(steps, {}, ahead, foundation=True)
        joined = destroying.joined(walking, shown)
        options = self.session.options
        if options.approve_destroys:
            # Empty until the walk lets a destroy through, so the record says the flag was given.
            self.record.data.setdefault(APPROVED_DESTROYS, [])
        self.record.save()
        planning.open()
        planned = planning.run(joined, renewing=True)
        walked = joined.part(ids)
        applying = Applying(
            planning,
            walked,
            [item for item in planned if item.id in ids],
            command="dp-instance foundation destroy",
            auto_approve=options.approve_destroys,
            approve_destroys=options.approve_destroys,
            marking=False,
            deregistering=frozenset(),
            destroying=True,
            ahead=[item for item in planned if item.id in ahead],
            approved=approved,
            by_flag=by_flag,
            continued=continued,
            nothing=BACK_IN_CHECKOUT if continued else NOTHING_APPLIED,
        )
        return applying.walk(), applying

    def preflight(self, declared: Declaration) -> str | None:
        """Run Infrastructure's preflight from the checkout, with the messages `dp-instance
        preflight` gives, and return what it says once it passes; one that doesn't pass ends the
        command. None when it has none."""
        if not declared.preflight:
            return None
        check = Check(INFRASTRUCTURE, COMPONENT, COMMAND, declared.preflight)
        Preflights(
            self.session, self.record, self.manifest, self.copies, frozenset({COMPONENT})
        ).run([check], lambda: self.header(running.UNKNOWN))
        return preflights_passed(1)

    def moved(self, planning: Planning, move: str) -> bool:
        """Whether the component says its Terraform state is in its account, from its plan of
        the move."""
        block = Block("", planning.footer)
        block.message = "Reading where the Terraform state is"
        cli = planning.cli(INFRASTRUCTURE, COMMAND)
        arguments = ["plan", "--step", move, "--platform-version", self.manifest.platform_version]
        call = self.screen.run_live(block, cli.run, *arguments, "--json")
        said = moved(call)
        if said is None:
            raise failed(
                naming(
                    f"{COMMAND} didn't say where its Terraform state is: {call.message}",
                    call.waiting.get("command"),
                )
            )
        return said

    def steps(
        self,
        planning: Planning,
        declarations: dict,
        initial: InitialDeploymentDeclared,
        *,
        moved: bool,
    ) -> Graph:
        """Infrastructure's steps through the one its initial deployment ends at; once the state
        has moved, only those after the move."""
        nodes = [node for node in order(planning.repositories, declarations)]
        names = [node.step.name for node in nodes]
        for name in (initial.move, initial.through):
            if name not in names:
                raise failed(
                    f"{COMMAND} names {name} in its initial deployment, which isn't a step."
                )
        walked = graph(nodes[: names.index(initial.through) + 1], planning.published())
        if not moved:
            return walked
        # From the whole order, since the graph leaves out the steps switched off.
        rest = nodes[names.index(initial.move) + 1 : names.index(initial.through) + 1]
        part = walked.part({node.id for node in rest})
        if rest and not part.nodes:
            raise failed(
                f"Every step of {COMMAND}'s initial deployment after its move is switched off: "
                f"{', '.join(node.step.name for node in rest)}. Nothing has changed."
            )
        return part

    def applied(self, node: Node, ended: Applied) -> None:
        """Once the move has applied, the state is in its account: create the shared state there
        and take the run lock."""
        if node.step.name == self.move and ended.status == APPLIED and not self.locked:
            _share(self.checkout)
            self.lock()


def _in_checkout(steps: tuple[Node, ...]) -> set[str]:
    """Which of ``steps`` the teardown destroys once the state is back in the checkout."""
    return {
        node.id
        for node in steps
        if destroying.destroyable(node) or node.step.destroy == destroying.FOUNDATION
    }


def _refuse_left(found: dict, nodes: tuple[Node, ...]) -> None:
    """Refuse the Foundation's destroy while the Component Outputs record another component, or
    an output of an Infrastructure step outside the Foundation, naming what is left."""
    components = sorted(applied.registered(found) - {COMPONENT})
    published = applied.published(found)
    steps = [
        node.step.name
        for node in nodes
        if node.step.destroy != destroying.FOUNDATION
        and any(f"{COMPONENT}/{name}" in published for name in node.step.outputs)
    ]
    left = [
        *components,
        *(f"{COMPONENT}/{step}" for step in steps),
    ]
    if left:
        raise failed(
            naming(
                f"{', '.join(left)} {'is' if len(left) == 1 else 'are'} still deployed: the "
                "Foundation goes last. Nothing has changed.",
                "dp-instance destroy --instance",
            )
        )


def _committed(checkout: Path) -> None:
    """Refuse a checkout with changes not committed, since the apply deploys only what is."""
    found = gitops.git("status", "--porcelain", "--untracked-files=all", cwd=checkout).stdout
    changed = [line[3:] for line in found.splitlines() if line[3:]]
    if changed:
        named = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if changed[3:] else "")
        raise failed(
            f"{checkout.name} has changes not committed, {named}: commit them on main, then run "
            "the apply again; nothing was applied."
        )


def plan(screen: Screen, start: Path, options: Options) -> Result:
    checkout, root = _checkout(start)
    return Foundation(Session(options, root, screen=screen), "plan", checkout).run()


def apply(screen: Screen, start: Path, options: Options) -> Result:
    checkout, root = _checkout(start)
    _committed(checkout)
    return Foundation(Session(options, root, screen=screen), "apply", checkout).run()


def destroy(screen: Screen, start: Path, options: Options) -> Result:
    checkout, root = _checkout(start)
    return Foundation(Session(options, root, screen=screen), "destroy", checkout).run()
