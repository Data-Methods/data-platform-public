"""`dp-instance initial-deployment init|plan|apply`: a new Platform Instance's first deployment,
of what its Terraform state account needs, and the work done once for the whole instance.

`init` takes the instance's own repository on GitHub, which must be empty, since the platform
adopts it only while it is. It gets the Infrastructure template into a new checkout named after
that repository (see `new_checkout`), sets the repository as its `origin`, copies the template's
sample configuration into its `config/` with the repository's address, commits that as the
baseline on `main`, so the instance's own configuration is the commits after it, and writes the
repository map. Then it stops for you to write and commit the configuration; `apply` deploys
only what is committed. Its run record keeps the release's manifest, so the commands after it
know a candidate.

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

Each keeps a run record in `.dp-instance/runs/` of the folder that holds the checkout. Once the
component says the state is in its account, the walk creates the instance's shared state there
and takes the run lock, which lives in it. Once the initial deployment is finished, the apply
keeps this workstation's template keys in the Platform Infrastructure Key Vault.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path

from . import (
    applied,
    gitops,
    membership,
    new_checkout,
    places,
    running,
    synced,
    targets,
    template_access,
)
from .components import Log
from .declaration import INTERFACE, Declaration
from .declaration import InitialDeployment as InitialDeploymentDeclared
from .instance import (
    INFRASTRUCTURE,
    Instance,
    Mapped,
    state_folder,
    stored_path,
    unmapped_infrastructure,
)
from .manifest import Manifest, family, parse, published
from .outcome import NO_CHANGES, Result, Stop, failed, naming
from .preflight import Check, Preflights, preflights_passed
from .record import Record, records, runs_folder
from .screen import Block, Screen
from .sequence import Node, order
from .session import Options, Session, releases_of
from .shared import Location, Shared, Stored
from .walk.applying import APPLIED, Applied, Applying, moved
from .walk.graph import Graph, graph
from .walk.planning import Planning, discard_saved, end, planned_ending

# The component and command that declare the initial deployment.
COMPONENT = "infrastructure"
COMMAND = "dp-infrastructure"
# Infrastructure's configuration: the instance, its state account and the repository's address.
COMPONENT_SETUP = Path("config/infrastructure/component_setup.json")
# How long the state account has to answer the header's read, in seconds.
ANSWERS_WITHIN = 5
# The kinds of run this command keeps.
INIT = "initial-deployment-init"
PLAN = "initial-deployment-plan"
APPLY = "initial-deployment-apply"
FINISHED = (
    "The initial deployment is finished, and main is on GitHub. `dp-instance apply` deploys the rest "
    "of the platform."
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


def _empty(repository: str) -> None:
    """Refuse a repository that can't be read, or that has any commit."""
    try:
        listed = gitops.remote_git("ls-remote", repository)
    except Stop as stop:
        raise failed(f"{repository} can't be read: {stop.message} Nothing was made.") from None
    if listed.stdout.strip():
        raise failed(
            f"{repository} has commits already. The instance's repository starts empty, since the "
            "platform adopts it only while it is; nothing was made."
        )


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
            f"{held} holds an instance's repository map: initial-deployment init starts a new instance, "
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
                f"No published Platform Version speaks contract number {INTERFACE}, which this "
                "dp-instance runs: name one, or a Candidate Manifest file, with --to; nothing was "
                "made."
            )
    manifest, channel = targets.target(releases, to)
    found = new_checkout.source(releases, manifest, channel, INFRASTRUCTURE)
    release = targets.title(manifest)
    record = Record.new(
        runs_folder(state_folder(root)),
        INIT,
        None,
        f"initial-deployment init: {release}, into {destination.name}",
        manifest_origin=manifest.origin,
        repository=repository,
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    screen.save_to(Log(record.log_path).write)
    screen.run_record(f"{record.folder.relative_to(root).as_posix()}/")
    screen.header(instance, running.NOT_APPLIED, works_on=f"Setting up the checkout, {release}")
    screen.begin("the checkout")
    try:
        with screen.busy(f"Reading {repository}"):
            _empty(repository)
        new_checkout.make(screen, instance, found, destination, [])
        gitops.git("remote", "add", "origin", repository, cwd=destination)
        new_checkout.sample(screen, destination)
        _write_repository(destination, repository)
        mapped = Mapped(
            destination.resolve(), stored_path(root, destination), repository, INFRASTRUCTURE
        )
        Instance(root, instance, [mapped]).save()
        gitops.git("add", "--all", cwd=destination)
        gitops.git(
            "commit",
            "--quiet",
            "-m",
            f"{release}: the template and its sample configuration",
            cwd=destination,
        )
        commit = gitops.git("rev-parse", "HEAD", cwd=destination).stdout.strip()
        screen.labelled(
            "Baseline:", f"main at {commit[:12]}, the template and its sample configuration"
        )
    except Stop as stop:
        record.stop("failed", stop.detail.get("reason", stop.status), stop.message)
        raise
    except KeyboardInterrupt:
        record.stop("failed", "interrupted", "Interrupted.")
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
    return Result("initial-deployment init", NO_CHANGES, message, detail)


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


def _share(checkout: Path, manifest: Manifest) -> None:
    """Create the instance's shared state, or stop naming the command that creates it, and store
    the manifest a candidate's deployment runs, which no published release holds."""
    shared = Shared.at(_location(checkout))
    try:
        shared.create()
        shared.ready()
        if not published(manifest.origin):
            shared.add_manifest(manifest, None, family(manifest.platform_version), ())
    except Stop as stop:
        raise failed(
            naming(
                f"The initial deployment's Terraform state is in its account. {stop.message}",
                shared.creation,
            )
        ) from None


def _init_manifest(state: Path) -> list[Stored]:
    """The manifest the instance's `initial-deployment init` set the checkout up at, as its run
    keeps it, which for a candidate no published release holds; none when it can't be read."""
    found = next(iter(records(state, (INIT,))), None)
    if found is None:
        return []
    origin = str(found.data.get("manifest_origin") or found.manifest_path)
    try:
        manifest = parse(found.manifest_path.read_text(encoding="utf-8"), origin)
    except (OSError, Stop):
        return []
    return [Stored(Path(origin).name, manifest, {})]


class InitialDeployment:
    """One `initial-deployment plan` or `apply`: dp-instance's walk over Infrastructure's steps
    through the step its initial deployment ends at."""

    def __init__(self, session: Session, operation: str, checkout: Path):
        self.session = session
        self.screen = session.screen
        self.operation = operation
        self.checkout = checkout
        self.copies = {INFRASTRUCTURE: checkout}
        self.manifest = targets.manifest_of(
            session.releases,
            places.records(self.copies),
            lambda: _init_manifest(session.instance.state),
        )
        self.record = Record.new(
            runs_folder(session.instance.state),
            PLAN if operation == "plan" else APPLY,
            None,
            f"initial-deployment {operation}: Infrastructure's steps through its initial deployment",
            manifest_origin=self.manifest.origin,
            command=f"dp-instance initial-deployment {operation}",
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
            self.held.enter_context(self.session.locked(f"initial-deployment {self.operation}"))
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
        except KeyboardInterrupt:
            self.record.stop("failed", "interrupted", "Interrupted.")
            raise
        except Stop as stop:
            # A stop before the header's read still has one above its message.
            self.header(running.UNKNOWN)
            self.record.result(stop.ends, stop.message)
            self.record.stop(stop.status, stop.detail.get("reason", stop.status), stop.message)
            raise
        finally:
            discard_saved(self.record.folder)

    def header(self, runs: str) -> None:
        """Show the command's opening, once."""
        doing = "Planning" if self.operation == "plan" else "Applying"
        works_on = running.works_on(
            f"{doing} initial deployment", targets.title(self.manifest), runs
        )
        self.screen.header(self.session.instance.key, runs, works_on=works_on)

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
            outputs = applied.attempt(session.instance, self.manifest, self.copies)
            return running.said(
                session.instance,
                session.releases,
                self.manifest,
                outputs,
                self.copies,
                lambda: _init_manifest(session.instance.state),
            )

    def walk(self) -> Result:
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
            _share(self.checkout, self.manifest)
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
        opening = planning.run(walked)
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
                command="dp-instance initial-deployment apply",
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
        # Once the initial deployment is finished, its plan says so, as its apply does.
        return end(
            planning,
            f"initial-deployment {self.operation}",
            ending,
            planned=planned and not finished,
        )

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
        after = {node.id for node in nodes[names.index(initial.move) + 1 :]}
        return walked.part(after)

    def applied(self, node: Node, ended: Applied) -> None:
        """Once the move has applied, the state is in its account: create the shared state there
        and take the run lock."""
        if node.step.name == self.move and ended.status == APPLIED and not self.locked:
            _share(self.checkout, self.manifest)
            self.lock()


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
    return InitialDeployment(Session(options, root, screen=screen), "plan", checkout).run()


def apply(screen: Screen, start: Path, options: Options) -> Result:
    checkout, root = _checkout(start)
    _committed(checkout)
    return InitialDeployment(Session(options, root, screen=screen), "apply", checkout).run()
