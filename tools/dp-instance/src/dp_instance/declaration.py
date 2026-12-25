"""A component's `steps --json` at contract number 4: what `dp-instance` relies on of a component.

A component is one ordered list of steps. A step is a deploy step, which the platform applies,
or a check on work someone outside does. Each names the steps of its own component it depends
on, the inputs it takes, among them other steps' outputs, and the outputs it publishes;
`walk.graph` builds the platform's graph from these.

A declaration names its contract as `interface`, never an engine or Platform Version, and this
module reads only number 4. A field it doesn't know is an addition, and is ignored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from typing import TYPE_CHECKING

from .outcome import UNREAD, Stop, failed

if TYPE_CHECKING:
    from .components import Cli

# The contract number this dp-instance runs, kept as data in `contract.json` so the Command
# Center reads it from the commit a candidate names.
CONTRACT = json.loads(
    resources.files(__package__).joinpath("contract.json").read_text(encoding="utf-8")
)
INTERFACE: int = CONTRACT["runs"]
# Who does a step's work: the platform, or someone outside, whose work the step checks.
DEPLOY = "deploy"
CHECK = "check"
# A step's destroy that is work of its own, such as deleting a secret.
FUNCTION = "function"
# A check's destroy that checks work done outside, such as a record removed from a hub's DNS.
ITEMS = "items"
# Reasons a component's `steps --json` ends in error that dp-instance acts on, and the command
# each names.
CONFIGURATION_BEHIND = "configuration-behind"
LOCAL_STATE = "local-state"


@dataclass(frozen=True)
class Input:
    name: str
    # Where its value comes from, such as `output:infrastructure/key_vaults`.
    source: str
    required: bool = True

    @property
    def output(self) -> tuple[str | None, str] | None:
        """The output it takes, as its component and name, or None for any other source.

        The component is None for an output of the step's own component.
        """
        kind, _, path = self.source.partition(":")
        if kind != "output":
            return None
        component, _, name = path.rpartition("/")
        return component or None, name


@dataclass(frozen=True)
class Step:
    name: str
    description: str
    # `DEPLOY` or `CHECK`.
    type: str
    # A Terraform step, `terraform`, or one the component does itself, `native`.
    kind: str = "native"
    # False when the configuration switches it off.
    enabled: bool = True
    # Earlier steps of its component it must follow without taking a value from them.
    depends_on: tuple[str, ...] = ()
    inputs: tuple[Input, ...] = ()
    # The names of the Component Outputs it publishes.
    outputs: tuple[str, ...] = ()
    # For a check: whether one that doesn't pass holds back the steps that depend on it.
    blocks: bool = False
    # How its destroy removes what it made: `terraform`, `function`, `makes-nothing`,
    # `foundation`, `items`, or None for a check with nothing to undo.
    destroy: str | None = None

    @property
    def check(self) -> bool:
        return self.type == CHECK


@dataclass(frozen=True)
class InitialDeployment:
    """A component's initial deployment: the step that moves its Terraform state into its
    account, and the step it ends at."""

    move: str
    through: str


@dataclass(frozen=True)
class Declaration:
    """One component's `steps --json`."""

    key: str
    command: str
    preflight: str | None
    steps: tuple[Step, ...]
    # Each step whose apply publishes a Managed Repository's adoption state, and the repository's
    # role.
    adoption_steps: Mapping[str, str] = field(default_factory=dict)
    # Each component it declares a dependency on, and whether the configuration switches it on;
    # an input from one switched off is absent.
    dependencies: Mapping[str, bool] = field(default_factory=dict)
    # The components among them it can't run without, which no presence switches off.
    required: frozenset[str] = frozenset()
    initial_deployment: InitialDeployment | None = None

    def step(self, name: str) -> Step | None:
        return next((step for step in self.steps if step.name == name), None)


def _step(data: dict) -> Step:
    if data["type"] not in (DEPLOY, CHECK):
        raise ValueError
    return Step(
        data["name"],
        data.get("description") or "",
        data["type"],
        data.get("kind") or "native",
        data.get("enabled") is not False,
        tuple(data.get("depends_on") or ()),
        tuple(
            Input(item.get("name") or "", item["source"], item.get("required") is not False)
            for item in data.get("inputs") or ()
        ),
        tuple(data.get("outputs") or ()),
        bool(data.get("blocks")),
        data.get("destroy"),
    )


def declaration(document: dict, command: str) -> Declaration:
    """Read a component's `steps --json` by the contract number it names and nothing else.

    A newer number names the dp-instance that reads it; an older one names the upgrade that comes
    first.
    """
    interface = document.get("interface") if isinstance(document, dict) else None
    # Only a whole number names a contract, not `true` or `3.0`.
    if type(interface) is int and interface != INTERFACE:
        message = (
            f"{command} speaks contract number {interface}, which this dp-instance doesn't read."
        )
        if interface > INTERFACE:
            raise Stop("failed", f"{message} Run `dp-instance self update`.", reason=UNREAD)
        raise failed(
            f"{message} Prepare the upgrade to a Platform Version whose components speak contract "
            f"number {INTERFACE}, with `dp-instance prepare --to <version>`."
        )
    try:
        if type(interface) is not int:
            raise ValueError
        component = document["component"]
        preflight = document.get("preflight")
        initial = document.get("initial_deployment")
        return Declaration(
            component["key"],
            component.get("command") or command,
            preflight["description"] if preflight else None,
            tuple(_step(step) for step in document["steps"]),
            {
                item["adoption"]["step"]: item["role"]
                for item in document.get("managed_repositories") or ()
            },
            {
                item["component"]: item.get("enabled") is not False
                for item in document.get("dependencies") or ()
            },
            required=frozenset(
                item["component"]
                for item in document.get("dependencies") or ()
                if not item.get("optional")
            ),
            initial_deployment=InitialDeployment(initial["move"], initial["through"])
            if initial
            else None,
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise failed(
            f"{command} steps --json isn't a declaration this dp-instance reads."
        ) from None


def refusal(result: dict, command: str) -> Stop | None:
    """The stop for a `steps --json` that ended in error with a reason dp-instance acts on, or
    None."""
    component = result.get("component") or command
    if result.get("reason") == CONFIGURATION_BEHIND:
        documents = ", ".join(result.get("documents") or ())
        return Stop(
            "failed",
            f"{component}'s configuration is behind the version its code expects"
            f"{f': {documents}' if documents else ''}. `dp-instance prepare` brings it forward.",
            reason=CONFIGURATION_BEHIND,
        )
    if result.get("reason") == LOCAL_STATE:
        return Stop(
            "failed",
            f"{component}'s initial deployment isn't finished: `dp-instance foundation "
            "apply` finishes it.",
            reason=LOCAL_STATE,
        )
    return None


def read(cli: Cli) -> Declaration:
    """A component's declaration, from its own `steps --json`.

    A failure is judged by its result's reason, never its exit code.
    """
    call = cli.run("steps", "--json")
    refused = refusal(call.result or {}, cli.command)
    if refused is not None:
        raise refused
    return declaration(cli.parsed(call, "steps", "--json"), cli.command)
