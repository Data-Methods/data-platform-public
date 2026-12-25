"""Deploy, upgrade and operate one Platform Instance from this workstation.

Everyday
  status                               where the instance stands; plans nothing
  prepare --to VERSION                 build an upgrade; --open-prs opens its pull requests
  plan [--to VERSION | --branch NAME]  plan main, an upgrade or a pushed branch; read only
  apply                                plan every step, ask, then apply main as merged on GitHub

Setup and access
  setup [--repository URL]             clone what's missing and map the Component Repositories
  preflight [--to VERSION]             each component's checks of this workstation
  template-access setup | check        set up or check this workstation's template access
  self update [--to VERSION]           install the dp-instance a Release Manifest names

Rare
  secret list | set | reload | rotate  list, set, reload or rotate secrets
  foundation init | plan | apply | destroy
                                       deploy a new instance's Foundation, or remove it last
  component init TEMPLATE --repository URL
                                       get a joining component's template and list it
  destroy --step | --component | --instance
                                       remove steps, components or the instance, newest first
  unlock RUN                           clear the run lock a hung command holds

`dp-instance COMMAND --help` says the rest. Every command takes --json: one JSON object per line
on stdout, ending with the result, and no question asked.

A command that finds the run lock held waits for it at a terminal, saying who holds it and for how
long, until it is released or Ctrl-C stops the wait; without a terminal, or with --json, it
refuses. The secret commands don't wait: at a terminal they ask whether to go on beside it,
and `secret set` with every field given goes on without asking.

Exit codes: 0, nothing is left to do. 2, something is left, and the result names each thing.
1, an error, wrong usage included.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import NoReturn

from . import (
    apply,
    components,
    destroy,
    foundation,
    gitops,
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
    targets,
    template_access,
    transient,
)
from .manifest import VERSION
from .outcome import ERROR, EXIT_CODES, NO_CHANGES, USAGE, Result, Stop, ended_by
from .screen import Screen
from .session import Options, Session, terminal

# The help of an option only Data Methods' own instances can use: it works, and a client's help
# leaves it out.
UNLISTED = argparse.SUPPRESS
# What `dp-instance` alone says, reading nothing.
ALONE = """\
dp-instance deploys, upgrades and operates one Platform Instance from this workstation.

dp-instance status    where the instance stands
dp-instance --help    every command"""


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
    # Without a terminal, the only way to approve apply and foundation apply.
    approving = Parser(add_help=False)
    approving.add_argument(
        "--auto-approve",
        action="store_true",
        help=(
            "Approve each change that destroys nothing without asking. A destroy or replacement "
            "still asks, at a terminal."
        ),
    )
    # Without a terminal, the only way to approve destroy and foundation destroy.
    destroy_approving = Parser(add_help=False)
    destroy_approving.add_argument(
        "--approve-destroys",
        action="store_true",
        help="Approve each destroy that names what it removes, without asking. The run record lists them.",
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
        # Written out, since argparse leaves the commands it doesn't list out of its own.
        usage="%(prog)s [-h] [--json] [--version] [COMMAND ...]",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=installed.said(),
        help="Show this dp-instance's version.",
    )
    # The description lists the commands, grouped, so argparse lists none of its own.
    commands = parser.add_subparsers(
        dest="command", metavar="COMMAND", help=argparse.SUPPRESS, prog="dp-instance"
    )
    commands.add_parser(
        "status", parents=[common], description="Show where the instance stands, planning nothing."
    )
    setup_parser = commands.add_parser(
        "setup",
        parents=[common],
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
    checking = commands.add_parser(
        "preflight",
        parents=[common],
        description=(
            "Run each component's own preflight, all at once: its checks of this workstation, its tools, "
            "its sign-in and its access. From main's code, or with --to that release's "
            "templates, against copies of origin/main in .dp-instance/plan/. With --to it also checks "
            "that Git has a user name and email. It changes nothing, starts "
            "no run and holds no run lock, so it runs beside any command, signed out and before the state "
            "account exists; each preflight says what it needs. Neither prepare, plan nor apply runs one; "
            "foundation plan runs Infrastructure's."
        ),
    )
    preparing = commands.add_parser(
        "prepare",
        parents=[common],
        description=(
            "Build an upgrade to a Platform Release on this workstation and show what changes in "
            "each repository. It builds in .dp-instance/prepare/, from main as GitHub holds it: "
            "each repository's upgrade where its template's commit differs, then that "
            "repository's components' migrate, committing what each wrote. It writes nothing else "
            "unless --open-prs pushes platform-<version> and opens or updates one pull request "
            "per repository. A person commits only values under config/ to a platform- branch, "
            "and prepare keeps those commits; any other commit there that dp-instance didn't "
            "write stops it before any push. It ends no-changes, 0, when nothing differs or every "
            "pull request merged; changes, 2, when something differs or a pull request is left to merge; or error, 1."
        ),
    )
    target = checking.add_mutually_exclusive_group()
    target.add_argument(
        "--to",
        metavar="VERSION",
        type=_target_or_main,
        help="A published Platform Version whose templates' checks run, such as 2026.11.0.",
    )
    _source_option(target)
    # Its own usage error, for a template `--source` names twice, which `main` refuses.
    checking.set_defaults(refused=checking.error)
    target = preparing.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--to",
        metavar="VERSION",
        type=_target_or_main,
        help="A published Platform Version, such as 2026.11.0.",
    )
    _source_option(target)
    preparing.set_defaults(refused=preparing.error)
    opening = preparing.add_mutually_exclusive_group()
    opening.add_argument(
        "--open-prs",
        action="store_true",
        help=(
            "Push the branch where it differs and open or update one pull request per repository "
            "it changes. It closes your own open pull request of another platform- branch in each "
            "repository it pushes to, and of its own branch in a repository the target no longer "
            "changes."
        ),
    )
    opening.add_argument(
        "--auto-merge",
        action="store_true",
        help=UNLISTED,
    )
    preparing.add_argument(
        "--auto-approve",
        action="store_true",
        help=UNLISTED,
    )
    planning = commands.add_parser(
        "plan",
        parents=[common],
        description=(
            "Plan every step of every component, read only: main as GitHub holds it; with --to "
            "the upgrade prepare builds, built here in .dp-instance/plan/; with --branch "
            "that branch in each repository that has it, the others at main. Plans go to the run's "
            "folder, and with --update-prs onto the open pull requests of the target or branch, in "
            "one comment per person, edited in place. It ends no-changes, 0; changes, 2, when a step "
            "has changes or is deferred or a check that blocks didn't pass; or error, 1. With "
            "--component or --step it plans that part alone."
        ),
    )
    subject = planning.add_mutually_exclusive_group()
    subject.add_argument(
        "--to",
        metavar="VERSION",
        type=_target_or_main,
        help="A published Platform Version, such as 2026.11.0.",
    )
    _source_option(subject)
    subject.add_argument(
        "--branch",
        metavar="NAME",
        type=_branch,
        help="Plan this branch as GitHub holds it, in each repository that has it, the others at main.",
    )
    planned = planning.add_mutually_exclusive_group()
    planned.add_argument(
        "--step",
        metavar="NAME",
        help=(
            "Plan one step alone, as things stand, by its name as a plan prints it, "
            "component/step, or its last part alone when only one step has it."
        ),
    )
    planned.add_argument("--component", metavar="KEY", help=_component_help("Plan"))
    planning.add_argument(
        "--update-prs",
        action="store_true",
        help=(
            "Write the plan in your comment on each open pull request of the target or branch, "
            "only while each holds exactly what was planned."
        ),
    )
    # Its own usage error, for `--update-prs` that has no pull requests, which `main` refuses.
    planning.set_defaults(refused=planning.error)
    applying = commands.add_parser(
        "apply",
        parents=[common, approving],
        description=(
            "Plan every step, show what will change, ask, then apply main as merged on GitHub. At a "
            "terminal, r runs a check that didn't pass again. With --component it plans and applies "
            "that component's steps alone, never an upgrade to another Platform Version, and names the "
            "components it leaves behind. With --step it does so for one step, and records no applied "
            "commit for its component."
        ),
    )
    alone = applying.add_mutually_exclusive_group()
    alone.add_argument(
        "--step",
        metavar="NAME",
        help=(
            "Apply one step alone, by its name as a plan prints it, component/step, or its last "
            "part alone when only one step has it, against what the components it reads from have "
            "published."
        ),
    )
    alone.add_argument("--component", metavar="KEY", help=_component_help("Apply"))
    applying.add_argument(
        "--approve-destroys",
        action="store_true",
        help=(
            "With --auto-approve, also approve each destroy and replacement the plan names, without "
            "asking. The run record lists them."
        ),
    )
    # Its own usage error, for `--approve-destroys` without `--auto-approve`, which `main` refuses.
    applying.set_defaults(refused=applying.error)
    destroying = commands.add_parser(
        "destroy",
        parents=[common, destroy_approving],
        description=(
            "Destroy what the platform made, newest first: steps, components, or every component "
            "but the Foundation. It plans each destroy, shows them with each step left standing "
            "that reads what they remove, and asks about them together, then again about each it "
            "can only plan in its turn."
        ),
    )
    destroying.add_argument(
        "--step",
        dest="destroy_steps",
        metavar="NAME",
        action="append",
        default=[],
        help=(
            "Destroy one step, by its name as a plan prints it, component/step, or its last part "
            "alone when only one step has it. Repeat it for more. A Foundation step is refused."
        ),
    )
    destroying.add_argument(
        "--component",
        dest="destroy_components",
        metavar="KEY",
        action="append",
        default=[],
        help=(
            "Destroy every step of one component but its Foundation steps, and delete its record "
            "from the Component Outputs. Repeat it for more."
        ),
    )
    destroying.add_argument(
        "--instance",
        action="store_true",
        help="Destroy every component, and every Infrastructure step but the Foundation's.",
    )
    # Its own usage error, for a scope given wrong, which `main` refuses.
    destroying.set_defaults(refused=destroying.error)
    foundation_parser = commands.add_parser(
        "foundation",
        parents=[common],
        description=(
            "Deploy a new instance's Foundation, its Terraform state account and what it needs "
            "once: init, plan, then apply. destroy removes it, once nothing else is deployed."
        ),
    )
    foundation_commands = foundation_parser.add_subparsers(
        dest="foundation", metavar="ACTION", required=True
    )
    starting = foundation_commands.add_parser(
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
            "address. Run it in a folder of its own, which no sync client manages. It takes an empty "
            "repository, or one a teardown kept for this instance, and refuses any other; a key Data "
            "Methods hasn't registered yet ends it with the request to send, making nothing."
        ),
    )
    starting.add_argument(
        "--repository",
        metavar="URL",
        required=True,
        help=(
            "The instance's own repository on GitHub, https://<host>/<owner>/<name>, empty or kept by a "
            "teardown for this instance: the checkout takes its name and its origin."
        ),
    )
    starting.add_argument(
        "--to",
        metavar="VERSION",
        type=_target,
        help="A published Platform Version, such as 2026.11.0.",
    )
    starting.add_argument(
        "--instance",
        metavar="KEY",
        help="The Platform Instance Key; by default, the one instance whose key for the template is here.",
    )
    foundation_commands.add_parser(
        "plan",
        parents=[common],
        help=(
            "Run Infrastructure's preflight, check the configuration and plan the steps the state account "
            "needs; changes nothing."
        ),
    )
    foundation_commands.add_parser(
        "apply",
        parents=[common, approving],
        help=(
            "Apply the steps the state account needs with local Terraform state, run their checks, "
            "move the state into the account and go on, in the same walk, through first-push, which "
            "pushes main. At a terminal, r runs a check that didn't pass again; or run it again to "
            "carry on, from this workstation, once the state has moved with only the steps after it."
        ),
    )
    foundation_commands.add_parser(
        "destroy",
        parents=[common, destroy_approving],
        help=(
            "Once destroy --instance has removed everything else, move the Terraform state back "
            "into this checkout and destroy the Foundation's steps, newest first, then purge the "
            "Key Vaults. The repository and its GitHub settings stay. Run it again to carry on "
            "after a stop."
        ),
    )
    joining_parser = commands.add_parser(
        "component", parents=[common], description="Get a joining component's template."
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
    _source_option(joins)
    # Its own usage error, for a template `--source` names twice, which `main` refuses.
    joins.set_defaults(refused=joins.error)
    unlocking = commands.add_parser(
        "unlock",
        parents=[common],
        description="Clear the run lock the named run holds, when its command hangs while its process is alive.",
    )
    unlocking.add_argument(
        "run", metavar="RUN", help="The run that holds the lock, as status names it."
    )
    itself = commands.add_parser(
        "self", parents=[common], description="Install another dp-instance."
    )
    itself_commands = itself.add_subparsers(dest="itself", metavar="ACTION", required=True)
    updating = itself_commands.add_parser(
        "update",
        parents=[common],
        help=(
            "Install the dp-instance a Release Manifest names: the manifest of the Platform Version "
            "the instance runs; outside an instance folder, the newest published one; or the one "
            "--to names."
        ),
    )
    updating.add_argument(
        "--to",
        metavar="VERSION",
        type=_target,
        help="A Platform Version, such as 2026.11.0.",
    )

    access = commands.add_parser(
        "template-access", parents=[common], description="Set up or check template access."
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
                help=UNLISTED,
            )

    secret = commands.add_parser(
        "secret", parents=[common], description="List, set, reload or rotate secrets."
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


def _component_help(doing: str) -> str:
    """What `--component` says of itself, for a plan or an apply."""
    return (
        f"{doing} one component's steps alone, by its key in config/infrastructure/components.json, "
        "such as datahub: against what the components it reads from have published."
    )


def _branch(text: str) -> str:
    """A `--branch` option's name: a branch Git takes, other than `main`."""
    if text == "main":
        raise argparse.ArgumentTypeError("names main, which a plain plan reads")
    if not gitops.BRANCH.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text} isn't a branch name dp-instance takes")
    return text


def _source_option(group: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup) -> None:
    """`--source TEMPLATE=REF`, once for each template, beside the group's other targets."""
    group.add_argument(
        "--source",
        metavar="TEMPLATE=REF",
        type=_source,
        action="append",
        help=UNLISTED,
    )


def _target(text: str) -> str:
    """A `--to` option's target: an existing Release Manifest file, else a Platform Version."""
    if Path(text).is_file() or VERSION.fullmatch(text):
        return text
    raise argparse.ArgumentTypeError(
        "takes a Platform Version, such as 2026.11.0, or a Release Manifest file"
    )


def _target_or_main(text: str) -> str:
    """A `--to` option's target where `main` may be one: each template's Development Repository
    `main`."""
    return text if text == targets.MAIN else _target(text)


def _source(text: str) -> tuple[str, str]:
    """A `--source` option's template and its ref, a branch or a full commit SHA."""
    template, equals, ref = text.partition("=")
    if not equals or not template_access.KEY.fullmatch(template) or not ref or ref != ref.strip():
        raise argparse.ArgumentTypeError(
            "takes TEMPLATE=REF: a Template Repository Key, then = and a branch or a full commit SHA"
        )
    return template, ref


def _sources(arguments: argparse.Namespace) -> dict[str, str] | None:
    """Each template `--source` names and its ref; a template named twice is wrong usage."""
    named: list[tuple[str, str]] = getattr(arguments, "source", None) or []
    for template in sorted({template for template, _ in named}):
        if sum(template == other for other, _ in named) > 1:
            arguments.refused(f"argument --source: names {template} twice")
    return dict(named) or None


def _field(text: str) -> tuple[str, str]:
    """A `FIELD=...` option's field, and what follows its first `=`."""
    name, equals, rest = text.partition("=")
    if not name or not equals:
        # Naming nothing of the argument, which could be a secret given by mistake.
        raise argparse.ArgumentTypeError("takes FIELD=..., a field's name, then =")
    return name, rest


def _dispatch(arguments: argparse.Namespace, screen: Screen) -> Result:
    start = Path.cwd()
    if arguments.command is None:
        screen.read()
        screen.blank()
        screen.note(ALONE)
        return Result("", NO_CHANGES, ALONE)
    template_access.refresh_managed_config()
    if arguments.command == "setup":
        return setup.setup(start, screen, arguments.repository)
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
        approve_destroys=getattr(arguments, "approve_destroys", False),
    )
    if arguments.command == "foundation":
        # These run before the instance is mapped or its state account exists, so with no session.
        if arguments.foundation == "init":
            return foundation.init(
                screen,
                start,
                arguments.to,
                arguments.instance,
                arguments.repository,
            )
        if arguments.foundation == "plan":
            return foundation.plan(screen, start, options)
        if arguments.foundation == "destroy":
            return foundation.destroy(screen, start, options)
        return foundation.apply(screen, start, options)
    session = Session(options, start, screen=screen)
    if arguments.command == "preflight":
        return preflight.preflight(session, arguments.to, arguments.sources)
    if arguments.command == "prepare":
        # Prepare and plan hold no run lock: each writes only its own copies.
        with session.recorded():
            return prepare.prepare(
                session,
                arguments.to,
                arguments.sources,
                open_prs=arguments.open_prs,
                auto_merge=arguments.auto_merge,
            )
    if arguments.command == "plan":
        with session.recorded():
            return plan.plan(
                session,
                arguments.step,
                to=arguments.to,
                sources=arguments.sources,
                branch=arguments.branch,
                update_prs=arguments.update_prs,
                component=arguments.component,
            )
    return _on_instance(session, arguments.command, arguments)


def _on_instance(session: Session, command: str, arguments: argparse.Namespace) -> Result:
    """Run a command on a found instance."""
    if command == "status":
        return status.status(session)
    if command == "unlock":
        return lock.unlock(session, arguments.run)
    component = getattr(arguments, "component", None)
    step = getattr(arguments, "step", None)
    # The lock names the one component or step an apply works on, as `apply --component datahub`.
    named = (
        command,
        getattr(arguments, "secret", None),
        getattr(arguments, "joining", None),
        *(("--component", component) if component else ()),
        *(("--step", step) if step else ()),
    )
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
                session, arguments.template, arguments.repository, arguments.sources
            )
        if command == "apply":
            return apply.apply(session, component, step)
        if command == "destroy":
            return destroy.destroy(
                session, arguments.destroy_steps, arguments.destroy_components, arguments.instance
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


@contextmanager
def interrupts_passed_on() -> Iterator[None]:
    """End the command as Ctrl-C does on Ctrl-C, a SIGTERM, or a SIGHUP as its terminal closes,
    once each component process it started has the interrupt and has ended, so it removes its
    saved plans and ends its run. The handlers it had before are put back as it ends."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    terminals = [output for output in (1, 2) if os.isatty(output)]
    received: set[int] = set()

    def hung_up(signum: int, frame: FrameType | None) -> None:
        """The terminal closed: what the command still writes goes nowhere, since writing to it
        fails, and a signal after the first never stops a step at once, as a second Ctrl-C does:
        a closing shell sends its own beside the system's."""
        received.add(signum)
        with open(os.devnull, "w") as nowhere:
            for output in terminals:
                os.dup2(nowhere.fileno(), output)
        if not components.stopping():
            _interrupt(signum, frame)

    def terminated(signum: int, frame: FrameType | None) -> None:
        """A session that ends can send its SIGTERM beside the hang-up, which already stops the
        command; any further one stops it at once."""
        beside = signum not in received and getattr(signal, "SIGHUP", None) in received
        received.add(signum)
        if not beside:
            _interrupt(signum, frame)

    handlers = {signal.SIGINT: _interrupt, signal.SIGTERM: terminated}
    # `nohup` starts a command with the signal ignored, so that it outlives its terminal.
    if sys.platform != "win32" and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        handlers[signal.SIGHUP] = hung_up
    before = {number: signal.signal(number, handler) for number, handler in handlers.items()}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def main(argv: list[str] | None = None) -> int:
    utf8_output()
    # On Windows, a dp-instance that ran during a self update's install would hold the files the
    # install replaces.
    wanted = self_update.held(self_update.LOCK) if self_update.windows() else None
    if wanted is not None:
        print(
            f"dp-instance {wanted} is being installed; run this again once "
            f"{self_update.LOG}'s last line says it is installed.",
            file=sys.stderr,
        )
        return EXIT_CODES[ERROR]
    components.no_interrupt()
    argv = sys.argv[1:] if argv is None else argv
    parser = _parser()
    try:
        arguments = parser.parse_args(argv)
        # What argparse's exclusive groups can't say: `--source` names each template once,
        # `--update-prs` needs a target or a branch and the whole plan, and `--approve-destroys`
        # needs `--auto-approve`.
        arguments.sources = _sources(arguments)
        if getattr(arguments, "update_prs", False):
            if not (arguments.to or arguments.sources or arguments.branch):
                arguments.refused(
                    "argument --update-prs: plain plan plans main, which has no pull requests"
                )
            if arguments.component or arguments.step:
                arguments.refused(
                    "argument --update-prs: writes the whole plan; leave out --component and --step"
                )
        if arguments.command == "destroy":
            named = arguments.destroy_steps or arguments.destroy_components
            if arguments.instance and named:
                arguments.refused("argument --instance: not allowed with --step or --component")
            if not (arguments.instance or named):
                arguments.refused("one of the arguments --step --component --instance is required")
        if (
            arguments.command == "apply"
            and arguments.approve_destroys
            and not arguments.auto_approve
        ):
            arguments.refused(
                "argument --approve-destroys: only allowed with argument --auto-approve"
            )
    except Usage as wrong:
        return wrong_usage(wrong, "--json" in argv)
    except SystemExit:
        # `--help` and `--version`, which print and end.
        return EXIT_CODES[NO_CHANGES]
    arguments.json = getattr(arguments, "json", False)
    screen = Screen(json_mode=arguments.json, interactive=terminal())
    # A retry's line goes straight to stderr; this saves it with what the screen prints.
    transient.save_to(screen.save)
    command = " ".join(
        part
        for part in (
            arguments.command,
            getattr(arguments, "access", None),
            getattr(arguments, "foundation", None),
            getattr(arguments, "joining", None),
            getattr(arguments, "secret", None),
            getattr(arguments, "itself", None),
        )
        if part
    )
    # At a terminal, one spinner runs from here; each section takes it over, and a question or a
    # stop ends it. Without a terminal, a line says the command is alive whenever nothing prints
    # for a while.
    screen.working()
    try:
        try:
            with interrupts_passed_on():
                result = _dispatch(arguments, screen)
        except (Stop, KeyboardInterrupt, OSError) as error:
            screen.read()
            if isinstance(error, OSError):
                # The run's log keeps where it came from; the screen says what it was.
                screen.save(traceback.format_exc())
            stop = ended_by(error)
            result = Result.stopped(command, stop)
            screen.blank()
            screen.note(
                stop.message,
                {"failed": "bold red", "decision": "bold yellow"}.get(stop.status, "bold orange1"),
            )
        # The time the command and each of its parts took.
        result.detail.update(screen.total())
    finally:
        screen.close()
        transient.save_to(None)
    screen.emit(result.describe())
    return result.code


if __name__ == "__main__":
    sys.exit(main())
