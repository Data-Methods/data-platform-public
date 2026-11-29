"""The `dp-instance` command line.

    dp-instance [status]                    where the instance stands, planning nothing
    dp-instance setup [--repository URL]    clone what's missing and map the Component Repositories
    dp-instance preflight [--to VERSION]    each component's own checks of this workstation
    dp-instance prepare [--to VERSION]      write your edits, or a Platform Version, into a change here,
        [--and-open | --update-open]        and open its pull requests, or add your commits to the open change
    dp-instance plan --local|--open|--main  plan the local change, the open change or main, read only:
        [--step NAME]                       every step, or the one named, and with --open
        [--update-pull-requests]            into its pull requests
    dp-instance apply                       plan every step, ask, and apply main as merged on GitHub
    dp-instance initial-deployment init     get the Infrastructure template into a new checkout here,
        --repository URL                    named after the instance's empty repository
        [--to VERSION] [--instance KEY]
    dp-instance initial-deployment plan|apply
                                            plan, or apply, what the Terraform state account needs,
                                            then what the instance needs once, through main's push
    dp-instance component init TEMPLATE --repository URL
                                            get a joining component's template beside the others,
                                            list it and map it
    dp-instance unlock RUN                  clear the run lock the named run holds
    dp-instance template-access setup|check
    dp-instance secret list|set|reload|rotate
    dp-instance self update [--to VERSION]  install the newest dp-instance that runs the platform,
                                            or VERSION
    dp-instance --version                   this dp-instance's version

Every command takes --json: one JSON object per line on stdout, ending with the result, and
no question asked. A result's status and its exit code are Terraform's: no-changes, 0; error, 1,
wrong usage included; changes, 2, when something is left, each thing named in the result's left.
Wrong usage with --json among the arguments ends in a result too, whose reason is usage.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import NoReturn

from . import (
    apply,
    components,
    initial_deployment,
    installed,
    joining,
    lock,
    plan,
    preflight,
    prepare,
    prompts,
    secrets,
    self_update,
    setup,
    status,
    template_access,
    transient,
)
from .outcome import ERROR, EXIT_CODES, NO_CHANGES, USAGE, Result, Stop
from .screen import Screen
from .session import Options, Session, terminal


class Usage(Exception):
    """Wrong usage: the parser that refused the arguments, and what it said."""

    def __init__(self, parser: argparse.ArgumentParser, message: str):
        super().__init__(message)
        self.parser = parser
        self.message = message


class Parser(argparse.ArgumentParser):
    """A parser, for each command too, that raises wrong usage instead of exiting, so `main`
    ends it."""

    def error(self, message: str) -> NoReturn:
        raise Usage(self, message)


def _parser() -> Parser:
    common = Parser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Write one JSON object per line to stdout, ending with the result; never ask.",
    )
    # Without a terminal, the only way to approve apply and initial-deployment apply.
    approving = Parser(add_help=False)
    approving.add_argument(
        "--auto-approve",
        action="store_true",
        help=(
            "Approve each change that destroys nothing without asking. A destroy or replacement, or "
            "a change that doesn't say whether it destroys, always needs a person at a terminal."
        ),
    )
    # Without a terminal, the only way to approve the secret commands.
    secret_approving = Parser(add_help=False)
    secret_approving.add_argument(
        "--auto-approve",
        action="store_true",
        help="Approve the rotation or restarts this command asks about, without asking.",
    )
    parser = Parser(
        prog="dp-instance",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"dp-instance {installed.version() or '(a local copy, not a published version)'}",
        help="Show this dp-instance's version.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser(
        "status", parents=[common], help="Show where the instance stands, planning nothing."
    )
    setup_parser = commands.add_parser(
        "setup",
        parents=[common],
        help="Clone the instance's Component Repositories that are missing here, and map them.",
        description=(
            "Clone the Client Infrastructure Repository from --repository when this folder has none, then "
            "every Component Repository its config/infrastructure/components.json names that is missing "
            "here, and map them in .dp-instance/repositories.json."
        ),
    )
    setup_parser.add_argument(
        "--repository",
        metavar="URL",
        help="The Client Infrastructure Repository's address, which setup clones into this folder.",
    )
    setup_parser.add_argument(
        "--auto-approve", action="store_true", help="Write the map setup found without asking."
    )
    checking = commands.add_parser(
        "preflight",
        parents=[common],
        help=(
            "Run each component's own checks of this workstation, from main's code or with --to a "
            "Platform Version's; holds no run lock."
        ),
        description=(
            "Run each component's own preflight, all at once: its checks of this workstation, its tools, "
            "its sign-in and its access. From main's code, or with --to the templates of that Platform "
            "Version, against copies of origin/main in .dp-instance/preflight/. It changes nothing, starts "
            "no run and holds no run lock, so it runs beside any command, signed out and before the state "
            "account exists; each preflight says what it needs. Neither prepare, plan nor apply runs one; "
            "initial-deployment plan runs Infrastructure's."
        ),
    )
    preparing = commands.add_parser(
        "prepare",
        parents=[common],
        help=(
            "Write a change into dp-instance's copies of the repositories: your branch's commits, or with "
            "--to an upgrade to a Platform Version. With --and-open, open its pull requests too."
        ),
        description=(
            "Write a change into dp-instance's copies of the repositories, in .dp-instance/prepare/, built "
            "again every time: main, with --to an upgrade to a Platform Version, which runs each "
            "repository's upgrade and each component's migrate and commits what each wrote, then your "
            "branch's commits. It records the change in "
            ".dp-instance/prepared.json, runs no step and pushes nothing; dp-instance plan --local then plans it. "
            "With --and-open it pushes the change's branches and opens one pull request per repository, "
            "unless another change is open; with --update-open it adds your commits to the open change. "
            "At a terminal, with no local change, a plain prepare asks "
            "what to prepare, your edits or an upgrade, and for an upgrade which Platform Version; with "
            "a local upgrade, whether to build it again or drop it for config edits. At a "
            "terminal, any prepare but an upgrade's first asks whether to commit your uncommitted edits "
            "first; an upgrade asks whether to include commits main hasn't, which are left out without a "
            "terminal. Each checkout it touches gets the result as dp-instance/change, and at a terminal "
            "it asks whether to switch to it. It ends changes, exit code 2, while there is a local change or "
            "a pull request it opened left to merge; or no-changes, 0."
        ),
    )
    for sub, what in (
        (checking, "The published Platform Version whose templates' checks run, such as 2026.8.0."),
        (
            preparing,
            "The published Platform Version to upgrade to, the next required stop, such as 2026.8.0.",
        ),
    ):
        target = sub.add_mutually_exclusive_group()
        target.add_argument("--to", metavar="VERSION", help=what)
        target.add_argument(
            "--candidate",
            metavar="FILE",
            # For Data Methods' own pre-release instance only: an unpublished Candidate Manifest.
            help=argparse.SUPPRESS,
        )
    preparing.add_argument(
        "--and-open",
        action="store_true",
        help="Push the change's branches and open its pull requests, as this prepare built it.",
    )
    # It keeps the open change's target, so it takes none: `target` is prepare's, the last above.
    target.add_argument(
        "--update-open",
        action="store_true",
        help=(
            "Add your commits to the instance's open change, on its branches as GitHub holds them, "
            "and open any of its pull requests missing."
        ),
    )

    # Its own usage error, for `--and-open` with `--update-open`, which `main` refuses.
    preparing.set_defaults(refused=preparing.error)
    preparing.add_argument(
        "--auto-approve",
        action="store_true",
        help=(
            "Open beside merged work no apply has applied, or add to another operator's open change, "
            "without asking."
        ),
    )
    planning = commands.add_parser(
        "plan",
        parents=[common],
        help="Plan every step of every component, read only, or one step with --step.",
        description=(
            "Plan every step of every component, read only: the local change (--local), the open "
            "change (--open) or main as GitHub holds it (--main). With none, a terminal asks and a "
            "script names the choices. A change main has moved past is planned only after a warning. "
            "Plans go to the run's folder, and with --open --update-pull-requests into its pull "
            "requests. It ends no-changes, 0; changes, 2, when a step has changes or is deferred or a "
            "check that blocks didn't pass; or error, 1."
        ),
    )
    which = planning.add_mutually_exclusive_group()
    which.add_argument("--local", action="store_true", help="Plan the local change.")
    which.add_argument("--open", action="store_true", help="Plan the open change.")
    which.add_argument("--main", action="store_true", help="Plan main as GitHub holds it.")
    planned = planning.add_mutually_exclusive_group()
    planned.add_argument(
        "--step",
        metavar="NAME",
        help="Plan one step alone, as things stand, by its full name: repository/component/step.",
    )
    planned.add_argument(
        "--update-pull-requests",
        action="store_true",
        help=(
            "With --open, write the plan into each of its pull requests' descriptions, while each "
            "is at the commit planned."
        ),
    )
    # Its own usage error, for `--update-pull-requests` without `--open`, which `main` refuses.
    planning.set_defaults(refused=planning.error)
    commands.add_parser(
        "apply",
        parents=[common, approving],
        help=(
            "Plan every step, show what will change, ask, then apply main as merged on GitHub, once the "
            "open change's pull requests merge. At a terminal, r runs a check that didn't pass again."
        ),
    )
    initial = commands.add_parser(
        "initial-deployment",
        parents=[common],
        help="Deploy a new instance's Terraform state account and what it needs once: init, plan, then apply.",
    )
    initial_commands = initial.add_subparsers(dest="initial", metavar="ACTION", required=True)
    starting = initial_commands.add_parser(
        "init",
        parents=[common],
        help=(
            "Get the Infrastructure template at a Platform Version into a new checkout here, set it up, "
            "copy the sample configuration, and stop."
        ),
        description=(
            "Get the Infrastructure template into a new checkout named after the instance's repository, "
            "at the newest published Platform Version or the one --to names, through this instance's "
            "template access key; build its environment, run its repo init, set the repository as its "
            "origin and copy the template's sample configuration into its config/, with the repository's "
            "address. Run it in a folder of its own, which no sync client manages. A repository with any "
            "commit is refused, and a key Data Methods hasn't registered yet ends it with the request to "
            "send, making nothing."
        ),
    )
    starting.add_argument(
        "--repository",
        metavar="URL",
        required=True,
        help=(
            "The instance's own repository on GitHub, https://<host>/<owner>/<name>, which must be empty: "
            "the checkout takes its name and its origin."
        ),
    )
    target = starting.add_mutually_exclusive_group()
    target.add_argument(
        "--to", metavar="VERSION", help="The published Platform Version, such as 2026.9.0."
    )
    target.add_argument("--candidate", metavar="FILE", help=argparse.SUPPRESS)
    starting.add_argument(
        "--instance",
        metavar="KEY",
        help="The Platform Instance Key; by default, the one instance whose key for the template is here.",
    )
    initial_commands.add_parser(
        "plan",
        parents=[common],
        help=(
            "Run Infrastructure's preflight, check the configuration and plan the steps the state account "
            "needs; changes nothing."
        ),
    )
    initial_commands.add_parser(
        "apply",
        parents=[common, approving],
        help=(
            "Apply the steps the state account needs with local Terraform state, run their checks, "
            "move the state into the account and go on, in the same walk, through first-push, which "
            "pushes main. At a terminal, r runs a check that didn't pass again; or run it again to "
            "carry on, from this workstation, once the state has moved with only the steps after it."
        ),
    )
    joining_parser = commands.add_parser(
        "component", parents=[common], help="Get a joining component's template."
    )
    joining_commands = joining_parser.add_subparsers(
        dest="joining", metavar="ACTION", required=True
    )
    joins = joining_commands.add_parser(
        "init",
        parents=[common],
        help=(
            "Get a joining component's template, at the instance's own release, into a new checkout beside "
            "the others, set it up, and write its entry in components.json."
        ),
    )
    joins.add_argument(
        "template",
        metavar="TEMPLATE",
        help="The Template Repository Key, such as data-platform-iot.",
    )
    joins.add_argument(
        "--repository",
        metavar="URL",
        required=True,
        help=(
            "The component's repository on GitHub, https://<host>/<owner>/<name>, which its entry in "
            "components.json names and the checkout takes as its origin."
        ),
    )
    joins.add_argument("--candidate", metavar="FILE", help=argparse.SUPPRESS)
    unlocking = commands.add_parser(
        "unlock",
        parents=[common],
        help="Clear the run lock the named run holds, when its command hangs while its process is alive.",
    )
    unlocking.add_argument(
        "run", metavar="RUN", help="The run that holds the lock, as status names it."
    )
    itself = commands.add_parser("self", parents=[common], help="Install another dp-instance.")
    itself_commands = itself.add_subparsers(dest="itself", metavar="ACTION", required=True)
    updating = itself_commands.add_parser(
        "update",
        parents=[common],
        help=(
            "Install the newest published dp-instance that runs the Platform Version main records, "
            "never an older one; outside an instance folder, the newest. Or the one --to names."
        ),
    )
    updating.add_argument(
        "--to", metavar="VERSION", help="An exact published dp-instance version, such as 9.0.0."
    )

    access = commands.add_parser(
        "template-access", parents=[common], help="Set up or check template access."
    )
    access_commands = access.add_subparsers(dest="access", metavar="ACTION", required=True)
    for name, text, default in (
        (
            "setup",
            "Set up template access: each key, its vault copy and SSH alias.",
            "every template in the repository map whose key the Platform Infrastructure Key Vault holds",
        ),
        ("check", "Check template access.", "every template set up here or mapped"),
    ):
        sub = access_commands.add_parser(name, parents=[common], help=text)
        sub.add_argument(
            "template", nargs="?", help=f"The Template Repository Key; by default, {default}."
        )
        sub.add_argument(
            "--instance",
            metavar="KEY",
            help="The Platform Instance Key; read from the map by default.",
        )
        if name == "setup":
            sub.add_argument(
                "--development",
                action="store_true",
                # For Data Methods' own pre-release instance only: a named template's key for its
                # Development Repository. Setup with no template restores every key the vault holds.
                help=argparse.SUPPRESS,
            )

    secret = commands.add_parser(
        "secret", parents=[common], help="List, set, reload or rotate secrets."
    )
    secret_commands = secret.add_subparsers(dest="secret", metavar="ACTION", required=True)
    listing = secret_commands.add_parser(
        "list",
        parents=[common],
        help="Every secret, or one: who supplies it, what reads it, its state.",
    )
    listing.add_argument("name", nargs="?", help="One secret; every secret by default.")
    setting = secret_commands.add_parser(
        "set",
        parents=[common, secret_approving],
        help="Replace the fields a person supplies of one secret.",
        description=(
            "Replace the fields a person supplies of one secret. Each field not given with --file "
            "or --value is asked for at a terminal; with every field given, nothing is asked but "
            "the restarts, which --auto-approve approves."
        ),
    )
    setting.add_argument("name", help="The secret to set.")
    setting.add_argument(
        "--file",
        metavar="FIELD=PATH",
        type=_field,
        action="append",
        default=[],
        help="Read a field from a file's text; repeat for each field.",
    )
    setting.add_argument(
        "--value",
        metavar="FIELD=VALUE",
        type=_field,
        action="append",
        default=[],
        help="Give a field that isn't secret; a secret one takes --file. Repeat for each field.",
    )
    reload = secret_commands.add_parser(
        "reload", parents=[common, secret_approving], help="Restart the readers that are behind."
    )
    reload.add_argument("name", nargs="?", help="One secret; every secret by default.")
    rotate = secret_commands.add_parser(
        "rotate", parents=[common, secret_approving], help="Rotate a platform-generated secret."
    )
    rotate.add_argument("name", help="The secret to rotate.")
    return parser


def _field(text: str) -> tuple[str, str]:
    """A `FIELD=...` option's field, and what follows its first `=`."""
    name, equals, rest = text.partition("=")
    if not name or not equals:
        # Naming nothing of the argument, which could be a secret given by mistake.
        raise argparse.ArgumentTypeError("takes FIELD=..., a field's name, then =")
    return name, rest


def _dispatch(arguments: argparse.Namespace, screen: Screen) -> Result:
    start = Path.cwd()
    if arguments.command == "setup":
        return setup.setup(start, screen, arguments.auto_approve, arguments.repository)
    if arguments.command == "template-access":
        if arguments.access == "setup":
            return template_access.setup(
                screen,
                start,
                arguments.template,
                instance=arguments.instance,
                development=arguments.development,
            )
        return template_access.check(screen, start, arguments.template, instance=arguments.instance)
    if arguments.command == "self":
        return self_update.self_update(screen, start, arguments.to)
    options = Options(
        json=arguments.json,
        auto_approve=getattr(arguments, "auto_approve", False),
    )
    if arguments.command == "initial-deployment":
        # These run before the instance is mapped or its state account exists, so with no session.
        if arguments.initial == "init":
            return initial_deployment.init(
                screen,
                start,
                arguments.to,
                arguments.candidate,
                arguments.instance,
                arguments.repository,
            )
        if arguments.initial == "plan":
            return initial_deployment.plan(screen, start, options)
        return initial_deployment.apply(screen, start, options)
    session = Session(options, start, screen=screen)
    command = arguments.command or "status"
    if command == "preflight":
        return preflight.preflight(session, arguments.to, arguments.candidate)
    return _on_instance(session, command, arguments)


def _on_instance(session: Session, command: str, arguments: argparse.Namespace) -> Result:
    """Run a command on a found instance."""
    if command == "status":
        return status.status(session)
    if command == "unlock":
        return lock.unlock(session, arguments.run)
    named = (command, getattr(arguments, "secret", None), getattr(arguments, "joining", None))
    # A secret command may go on beside another command's lock, once a person says so.
    secret = getattr(arguments, "secret", None) if command == "secret" else None
    anyway = {
        "set": "Set the secret",
        "reload": "Reload",
        "rotate": "Rotate the secret",
        "list": "List the secrets",
    }
    given = (
        prompts.Given.of(arguments.file, arguments.value) if secret == "set" else prompts.Given()
    )
    # `secret set` asks about another command's lock only once it knows a field is missing.
    with session.locked(
        " ".join(part for part in named if part), anyway.get(secret or ""), deferred=secret == "set"
    ):
        if command == "component":
            return joining.init(
                session, arguments.template, arguments.repository, arguments.candidate
            )
        if command == "prepare":
            return prepare.prepare(
                session,
                arguments.to,
                arguments.candidate,
                opening=arguments.and_open,
                updating=arguments.update_open,
            )
        if command == "apply":
            return apply.apply(session)
        if command == "plan":
            chosen = (
                plan.PREPARED
                if arguments.local
                else plan.PULL_REQUESTS
                if arguments.open
                else plan.MAIN
                if arguments.main
                else None
            )
            return plan.plan(
                session, arguments.step, chosen, updating=arguments.update_pull_requests
            )
        if arguments.secret == "list":
            return secrets.list_secrets(session, arguments.name)
        if arguments.secret == "set":
            return secrets.set_secret(session, arguments.name, given)
        if arguments.secret == "reload":
            return secrets.reload(session, arguments.name)
        return secrets.rotate(session, arguments.name)


def utf8_output() -> None:
    """Write UTF-8 to stdout and stderr whatever the console's code page. On Windows a pipe or a
    redirect takes the code page, such as cp1252, which can't encode characters such as the arrow
    in an upgrade's goal, and the command would stop at the first one."""
    for stream in (sys.stdout, sys.stderr):
        if (
            hasattr(stream, "reconfigure")
            and (stream.encoding or "").lower().replace("-", "") != "utf8"
        ):
            stream.reconfigure(encoding="utf-8", errors="replace")


def wrong_usage(wrong: Usage, json_mode: bool) -> int:
    """End a command whose arguments were refused, printing usage and error as argparse does,
    and with `--json` a result whose reason is `usage`, as a component's is."""
    wrong.parser.print_usage(sys.stderr)
    print(f"{wrong.parser.prog}: error: {wrong.message}", file=sys.stderr)
    result = Result(
        wrong.parser.prog.removeprefix("dp-instance").strip(),
        ERROR,
        wrong.message,
        detail={"reason": USAGE},
    )
    if json_mode:
        print(json.dumps(result.describe(), sort_keys=True), flush=True)
    return result.code


def _interrupt(signum: int, frame: FrameType | None) -> None:
    components.interrupted()
    raise KeyboardInterrupt


# The signals that end a command as Ctrl-C does: Ctrl-C itself, a SIGTERM, and on POSIX the
# SIGHUP of a terminal that closed.
INTERRUPTING = tuple(
    getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)
)


@contextmanager
def interrupts_passed_on() -> Iterator[None]:
    """End the command as Ctrl-C does on Ctrl-C, a SIGTERM, or a SIGHUP as its terminal closes,
    once each component process it started has the interrupt and has ended, so it removes its
    saved plans and ends its run. The handlers it had before are put back as it ends."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {number: signal.signal(number, _interrupt) for number in INTERRUPTING}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def main(argv: list[str] | None = None) -> int:
    utf8_output()
    components.no_interrupt()
    argv = sys.argv[1:] if argv is None else argv
    parser = _parser()
    try:
        arguments = parser.parse_args(argv)
        # What argparse's exclusive groups can't say: `--update-open` is in the group of `--to`
        # and `--candidate`, and `--update-pull-requests` in that of `--step`.
        if getattr(arguments, "and_open", False) and arguments.update_open:
            arguments.refused("argument --update-open: not allowed with argument --and-open")
        if getattr(arguments, "update_pull_requests", False) and not arguments.open:
            arguments.refused("argument --update-pull-requests: only allowed with argument --open")
    except Usage as wrong:
        return wrong_usage(wrong, "--json" in argv)
    except SystemExit:
        # `--help` and `--version`, which print and end.
        return EXIT_CODES[NO_CHANGES]
    arguments.json = getattr(arguments, "json", False)
    screen = Screen(json_mode=arguments.json, interactive=terminal())
    # A retry's line goes straight to stderr; this saves it with what the screen prints.
    transient.save_to(screen.save)
    command = (
        " ".join(
            part
            for part in (
                arguments.command,
                getattr(arguments, "access", None),
                getattr(arguments, "initial", None),
                getattr(arguments, "joining", None),
                getattr(arguments, "secret", None),
                getattr(arguments, "itself", None),
            )
            if part
        )
        or "status"
    )
    # At a terminal, one spinner runs from here; each section takes it over, and a question or a
    # stop ends it. Without a terminal, a line says the command is alive whenever nothing prints
    # for a while.
    screen.working()
    try:
        try:
            with interrupts_passed_on():
                result = _dispatch(arguments, screen)
        except Stop as stop:
            screen.read()
            result = Result.stopped(command, stop)
            screen.blank()
            screen.note(
                stop.message,
                {"failed": "bold red", "decision": "bold yellow"}.get(stop.status, "bold orange1"),
            )
        except KeyboardInterrupt:
            screen.read()
            result = Result(command, ERROR, "Interrupted.")
        # The time the command and each of its parts took.
        result.detail.update(screen.total())
    finally:
        screen.close()
        transient.save_to(None)
    screen.emit(result.describe())
    return result.code


if __name__ == "__main__":
    sys.exit(main())
