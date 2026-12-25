"""`dp-instance secret list|set|reload|rotate`: secrets day to day, with no plan and no Terraform.

Each component keeps its own secrets. dp-instance drives each component's `secret` commands and
asks for every approval itself, so a component it runs never prompts. When a command stops for a
decision, dp-instance shows it and, once a person approves it at a terminal or `--auto-approve`
covers it, runs the command again with `--auto-approve`, which does exactly what was shown.
Values are never printed.

Each command holds the run lock, or goes on beside another's, and runs the components' commands in
copies of its own at `origin/main`, never your checkout nor an apply's copies, so a secret the
release being applied adds is found. A supplied secret may also change by a new version written in Key Vault by any means; `reload`
then restarts the readers that are behind. Components answer by contract number 3: a decision
to approve or values to supply end `changes`, and a secret a component doesn't declare ends in
error, `not-mine`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from rich.text import Text

from . import active, declaration, places, prompts, record, targets
from .components import NOT_MINE, PROGRESS, Call, Cli, Log, built, each, usage
from .instance import walked
from .outcome import CHANGES, ERROR, NO_CHANGES, Result, Stop, failed, waiting
from .screen import WORKING, Screen
from .session import Session

# The line a component prints for each secret whose readers it restarted.
RESTARTED = re.compile(r"\S+: restarted .+\.")
# The state of a secret that needs nothing done.
CURRENT = "current"
# The command that shows one secret in full.
DETAILS = "dp-instance secret list <name>"


@dataclass(frozen=True)
class Holder:
    """A component that may keep secrets, and its CLI."""

    repository: str
    component: str
    cli: Cli


def holders(session: Session, operation: str) -> tuple[list[Holder], record.Record]:
    """Each component that may keep secrets in the release `main` records, and the command's run
    record.
    """
    with session.screen.busy("Fetching each repository"):
        _, copies = session.mains(session.own_set(places.SECRET))
    manifest, standing = targets.on_main(active.on_main(copies), session.releases)
    targets.refuse_older(session.releases, standing)
    run = record.Record.new(
        record.runs_folder(session.instance.state),
        "secret",
        operation,
        f"secret {operation}",
        manifest_origin=manifest.origin,
    )
    session.name(run)
    session.screen.run_record(session.relative(run.folder) + "/")
    log = Log(run.log_path)
    session.screen.save_to(log.write)
    found = [
        Holder(repository.key, component.key, Cli(component.command, copies[repository.key], log))
        for repository in walked(copies)
        for component in repository.components
    ]
    return found, run


def _listing(session: Session, found: list[Holder], doing: str) -> list[tuple[Holder, dict]]:
    """Every component's secrets, read one component at a time."""
    screen = session.screen
    secrets = []
    reading = f"{doing} every component's secrets"
    with screen.busy(reading):
        for number, holder in enumerate(found, 1):
            screen.working(f"{doing} {holder.component}'s secrets ({number} of {len(found)})")
            call = holder.cli.run("secret", "list", "--json")
            _refuse(holder, call)
            if usage(call):
                continue  # a component that keeps no secrets has no `secret` commands
            if _waits(call):
                raise _waiting(call)
            if call.status != NO_CHANGES:
                raise failed(f"{holder.component} couldn't list its secrets: {call.message}")
            secrets += [(holder, event) for event in call.events if event.get("event") == "secret"]
    return secrets


def _unknown(name: str) -> Stop:
    return failed(f"No component keeps a secret named {name}.")


class _Held(Log):
    """A log that keeps a command's lines until its answer says how they go in the run's log."""

    def __init__(self) -> None:
        super().__init__(None)
        self.lines: list[str] = []

    def write(self, line: str) -> None:
        self.lines.append(line)


def _answer(holder: Holder, *arguments: str) -> tuple[Holder, Call]:
    """A component's answer to a secret command that names one secret.

    A component that doesn't declare the secret ends in error, as its contract says; here that
    only means another component keeps it, so the run's log says so in a plain line in place of
    its error.
    """
    held = _Held()
    call: Call | None = None
    try:
        call = replace(holder.cli, log=held).run(*arguments)
    finally:
        # Written however the call ends, so one that fails to start or is interrupted keeps its
        # command and what it wrote.
        if call is not None and call.reason == NOT_MINE:
            held.lines[1:] = [f"   {call.message}"]
        for line in held.lines:
            holder.cli.log.write(line)
    return holder, call


def _ask(found: list[Holder], name: str, *command: str) -> tuple[Holder, Call]:
    """The component that keeps ``name``, and its answer, asking every component at once.

    A component that doesn't declare the secret answers `not-mine` before it reaches any cluster
    or vault.
    """
    built([holder.cli for holder in found])
    answers = each(lambda holder: _answer(holder, "secret", *command, "--json"), found)
    for holder, call in answers:
        _refuse(holder, call)
    owners = [
        (holder, call) for holder, call in answers if not (usage(call) or call.reason == NOT_MINE)
    ]
    if not owners:
        raise _unknown(name)
    if len(owners) > 1:
        raise failed(
            f"{' and '.join(holder.component for holder, _ in owners)} each answer for {name}."
        )
    return owners[0]


def _named(found: list[Holder], name: str) -> list[tuple[Holder, dict]]:
    """``name``, read by the component that keeps it."""
    holder, call = _ask(found, name, "list", name)
    if _waits(call):
        raise _waiting(call)
    if call.status != NO_CHANGES:
        raise failed(f"{holder.component} couldn't read {name}: {call.message}")
    return [(holder, event) for event in call.events if event.get("event") == "secret"]


def _owner(found: list[Holder], name: str) -> Holder:
    return _named(found, name)[0][0]


def list_secrets(session: Session, name: str | None) -> Result:
    screen = session.screen
    found, run = holders(session, "list")
    screen.header(session.instance.key)
    screen.begin("the secrets")
    secrets = _named(found, name) if name else _listing(session, found, "Reading")
    for _, event in secrets:
        if event.get("source") == "environment":
            # The vault can still hold a version, whose age isn't the age of the value in use.
            event["version_created"] = None
    if name:
        for holder, event in secrets:
            _show_secret(session.screen, holder, event)
    elif secrets:
        _show_secrets(session.screen, secrets)
    else:
        screen.blank()
        screen.note("No component keeps secrets.")
    shown = [
        {
            "component": holder.component,
            **{key: value for key, value in event.items() if key != "event"},
        }
        for holder, event in secrets
    ]
    run.complete(NO_CHANGES, None)
    return Result("secret list", NO_CHANGES, None, detail={"secrets": shown})


def _supplier(event: dict) -> str:
    return "you" if event.get("supplied_by") == "you" else "the platform"


def _changed(event: dict) -> str:
    """The day, in UTC, a secret's current version was made; nothing where the vault holds none,
    the environment supplies it or its component, of an earlier release, doesn't say."""
    return str(event.get("version_created") or "")[:10]


def _state(event: dict) -> Text:
    """A secret's state, coloured when it needs action."""
    state = str(event.get("state"))
    return Text(state, style="" if state == CURRENT else "yellow")


def _show_secrets(screen: Screen, secrets: list[tuple[Holder, dict]]) -> None:
    """Every secret under its component, a line each: its name, who supplies it, the day it was
    last changed and its state."""
    width = max(len(str(event.get("name"))) for _, event in secrets)
    supplier = max(len(_supplier(event)) for _, event in secrets)
    changed = max(len(_changed(event)) for _, event in secrets)
    shown = None
    screen.blank()
    for holder, event in secrets:
        if holder != shown:
            screen.print(Text(holder.component, style="bold"))
            shown = holder
        screen.print(
            Text.assemble(
                f"- {str(event.get('name')):<{width}}   {_supplier(event):<{supplier}}   ",
                f"{_changed(event):<{changed}}   " if changed else "",
                _state(event),
            )
        )
    behind = sum(event.get("state") != CURRENT for _, event in secrets)
    said = (
        "Every secret is current."
        if not behind
        else f"{behind} of {len(secrets)} secrets {'isn' if behind == 1 else 'aren'}'t current."
    )
    screen.blank()
    screen.note(said, "green" if not behind else "yellow")
    screen.labelled("Details:", DETAILS)


def _show_secret(screen: Screen, holder: Holder, event: dict) -> None:
    """One secret in full: what it's for, where it's kept, who supplies and reads it, when
    it was last changed and its state."""
    screen.blank()
    screen.print(Text(str(event.get("name")), style="bold"))
    if event.get("description"):
        screen.note(str(event["description"]))
    screen.labelled("Component:", holder.component)
    screen.labelled("Vault:", str(event.get("vault")))
    screen.labelled("Supplied by:", _supplier(event))
    if _changed(event):
        screen.labelled("Last changed:", _changed(event))
    screen.labelled("Read by:", ", ".join(event.get("readers") or []) or "nothing restarts for it")
    screen.labelled("State:", _state(event))
    if not event.get("rotatable"):
        screen.labelled("Rotation:", "not rotatable")


def _approve(session: Session, call: Call, command: str, restarts: str | None) -> None:
    """Show a component's decision and ask a person at a terminal to approve it.

    ``restarts`` names the readers a rotation restarts. Without a terminal, stop, naming the
    command to run at one or with `--auto-approve`.
    """
    decision = (call.result or {}).get("decision") or {}
    screen = session.screen
    screen.blank()
    screen.labelled("Decision:", str(decision.get("summary")), "bold yellow")
    if restarts is not None:
        screen.labelled("Restarts:", restarts)
    if session.interactive:
        if screen.choose([("y", "go ahead"), ("n", "stop")], "Approve?") == "y":
            return
        raise Stop("decision", "Not approved; nothing more was done.")
    said = f"{decision.get('summary')}: needs approval, at a terminal or with --auto-approve."
    raise Stop("decision", said)


def _drive(
    session: Session,
    holder: Holder,
    arguments: list[str],
    command: str,
    values: dict[str, dict[str, str]] | None = None,
    restarts: str | None = None,
) -> tuple[Call, list[str]]:
    """Run a component's secret command, approving its decision here, and return the last call.

    Once approved, the command runs again with `--auto-approve`, which the component takes as the
    approval. A command for one secret stops for one decision, so a decision after approval is
    refused. ``values`` go to every run's stdin. Every `<secret>: restarted <readers>.` line the
    runs print is returned too.
    """
    restarted: list[str] = []
    auto = session.options.auto_approve
    approved = False
    while True:
        call = holder.cli.run(
            *arguments,
            "--json",
            *(["--auto-approve"] if auto else []),
            stdin=values,
            on_event=lambda event: _waited(session.screen, event),
        )
        lines = [line.strip() for line in call.stderr if RESTARTED.fullmatch(line.strip())]
        restarted += lines
        decision = (call.result or {}).get("decision") if call.status == CHANGES else None
        if not decision:
            return call, restarted
        said = decision.get("summary") or "it named no summary"
        if approved:
            raise failed(f"The component stopped for a decision it can't take: {said}")
        if auto:
            raise Stop(
                "decision",
                f"{said}: --auto-approve doesn't cover it, which needs a person at a terminal.",
            )
        for line in lines:
            session.screen.note(line)
        _approve(session, call, command, restarts)
        auto = approved = True


def _waited(screen: Screen, event: dict) -> None:
    """Say what the component says it waits for, such as a reader that restarts."""
    if event.get("event") == PROGRESS:
        screen.working(event.get("message") or WORKING)


def _report(session: Session, holder: Holder, call: Call, command: str) -> Result:
    _refuse(holder, call)
    screen = session.screen
    for line in call.stderr:
        if line.strip():
            screen.note(line)
    if call.status == NO_CHANGES:
        return Result(command, NO_CHANGES, f"{holder.component}: done.")
    if _waits(call):
        raise _waiting(call)
    raise failed(f"{holder.component}: {call.message}")


def _waits(call: Call) -> bool:
    """Whether a component's secret command waits on something outside it, such as a sign-in."""
    return bool(call.waiting) and call.status in (CHANGES, ERROR)


def _waiting(call: Call) -> Stop:
    """The command's stop for what a component waits on, naming what a person runs first."""
    return waiting(call.message, command=call.waiting.get("command"))


def reload(session: Session, name: str | None) -> Result:
    found, run = holders(session, "reload")
    session.screen.header(session.instance.key)
    session.screen.begin("the secrets")
    command = "dp-instance secret reload" + (f" {name}" if name else "")
    if name:
        chosen = [(_owner(found, name), name)]
    else:
        # One secret at a time, so each one's restarts are asked for in turn.
        chosen = [
            (holder, str(event.get("name")))
            for holder, event in _listing(session, found, "Reading")
            if event.get("state") != CURRENT
        ]
    restarted = []
    shown = None
    for holder, secret in chosen:
        if holder != shown:
            session.screen.begin(holder.component)
            session.screen.blank()
            session.screen.labelled("Component Name:", Text(holder.component, style="bold"))
            shown = holder
        call, lines = _drive(session, holder, ["secret", "reload", secret], command)
        _report(session, holder, call, "secret reload")
        restarted += lines
    message = " ".join(restarted) or "No reader was behind."
    run.complete(NO_CHANGES, message)
    return Result("secret reload", NO_CHANGES, message)


def rotate(session: Session, name: str) -> Result:
    found, run = holders(session, "rotate")
    session.screen.header(session.instance.key)
    session.screen.begin("the secrets")
    ((holder, event),) = _named(found, name)
    session.screen.begin(holder.component)
    session.screen.blank()
    session.screen.labelled("Component Name:", Text(holder.component, style="bold"))
    # A rotation restarts every reader, since each started before the new version.
    restarts = ", ".join(event.get("readers") or []) or "nothing reads it"
    command = f"dp-instance secret rotate {name}"
    call, _ = _drive(session, holder, ["secret", "rotate", name], command, restarts=restarts)
    result = _report(session, holder, call, "secret rotate")
    run.complete(result.status, result.message)
    return result


def set_secret(session: Session, name: str, given: prompts.Given) -> Result:
    """Take a secret's values from the command line or a person at a terminal, and have its
    component write them.

    The values go to the component alone. With every field given, nothing is asked but the
    restarts, which are asked for as `reload` does.
    """
    found, run = holders(session, "set")
    screen = session.screen
    screen.header(session.instance.key)
    command = f"dp-instance secret set {name}"
    screen.begin("the secrets")
    with screen.busy(f"Asking which component keeps {name}"):
        holder, asked = _ask(found, name, "set", name)
    screen.begin(holder.component)
    screen.blank()
    screen.labelled("Component Name:", Text(holder.component, style="bold"))
    supply = ((asked.result or {}).get("values") or {}).get("supply")
    if asked.status != CHANGES or not supply:
        _report(session, holder, asked, "secret set")
        raise failed(f"{holder.component} named no values to supply for {name}.")
    prompts.check(supply, given)
    left = prompts.missing(supply, given)
    if left and not session.interactive:
        raise prompts.refuse_missing(left)
    # Giving every value states the intent to set it, so another command's lock isn't asked about.
    session.beside_lock(asked=bool(left))
    screen.blank()
    screen.note(f"The values go to {holder.cli.command} alone, and nowhere else.")
    values = prompts.supply(screen, supply, given)
    screen.blank()
    call, restarted = _drive(
        session, holder, ["secret", "set", name, "--values-from-stdin"], command, values
    )
    _report(session, holder, call, "secret set")
    message = " ".join([f"{name}: set.", *restarted])
    run.complete(NO_CHANGES, message)
    return Result("secret set", NO_CHANGES, message)


def _refuse(holder: Holder, call: Call) -> None:
    """Stop for a component that can't run its secret commands yet, naming what comes first."""
    refused = declaration.refusal(call.result or {}, holder.cli.command)
    if refused is not None:
        raise refused
