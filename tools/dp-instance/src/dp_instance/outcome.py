"""Result statuses, exit codes and the stop every command can end with.

A command ends as a component does, with a result status and an exit code that follow
Terraform's: `no-changes` 0, `error` 1 (wrong usage included), or `changes` 2 when something is
left; a `changes` result names each thing left. A stop ends a command early: `failed` ends it in
`error`, and a `decision`, `values` or `waiting` stop ends it in `changes`. A wait for a sign-in
to renew ends in `error`, as a component's does, because the command did nothing it was asked.
"""

from __future__ import annotations

import errno
from dataclasses import dataclass, field
from typing import Any

NO_CHANGES = "no-changes"
ERROR = "error"
CHANGES = "changes"
EXIT_CODES = {NO_CHANGES: 0, ERROR: 1, CHANGES: 2}

# What a command can leave: a step with changes, a step deferred behind another, a check that
# didn't pass, and a question nobody answered.
CHANGE = "change"
DEFERRED = "deferred"
CHECK = "check"
QUESTION = "question"

# Each stop status: the result status its command ends with, and the kind of thing it leaves.
STOPS = {
    "failed": (ERROR, None),
    "decision": (CHANGES, QUESTION),
    "values": (CHANGES, CHECK),
    "waiting": (CHANGES, CHECK),
}
# What a step's line says while the run waits on each.
WAITING_FOR = {"values": "waiting: values", "waiting": "waiting"}


@dataclass(frozen=True)
class Left:
    """One thing a command leaves, at a step named `repository/component/step` or at none."""

    entry: str | None
    kind: str
    summary: str

    def describe(self) -> dict:
        return {"entry": self.entry, "kind": self.kind, "summary": self.summary}


class Stop(Exception):
    """A command ends early: ``status`` says what's needed, and the message says what a person
    does about it."""

    def __init__(self, status: str, message: str, **detail: Any):
        super().__init__(message)
        if status not in STOPS:
            raise ValueError(f"Not a stop status: {status}")
        self.status = status
        self.message = message
        self.detail = detail

    @property
    def sign_in(self) -> bool:
        """Whether it waits on a sign-in to renew: a wait that names the command to run first."""
        return self.status == "waiting" and bool((self.detail.get("waiting") or {}).get("command"))

    @property
    def ends(self) -> str:
        """The status of the result its command ends with."""
        return ERROR if self.sign_in else STOPS[self.status][0]

    def left(self, entry: str | None = None) -> tuple[Left, ...]:
        """What it leaves, at ``entry`` when it stopped at a step: nothing, when it ends in
        error."""
        kind = STOPS[self.status][1]
        return (Left(entry, kind, self.message),) if kind and self.ends == CHANGES else ()

    @property
    def code(self) -> int:
        return EXIT_CODES[self.ends]


@dataclass(frozen=True)
class SignIn:
    """A sign-in a step ended on: the command that renews it, where one does; otherwise the
    message says what to run, in order."""

    command: str | None = None


# The stop reason for wrong usage, such as a step that doesn't exist, which no preflight fixes.
USAGE = "usage"


# The stop reason for a release whose manifest or component declaration this dp-instance can't
# read, which the newest dp-instance can.
UNREAD = "newer-dp-instance"


def failed(message: str) -> Stop:
    return Stop("failed", message)


def ended_by(error: Stop | KeyboardInterrupt | OSError) -> Stop:
    """The stop that an error ending a command comes to: its own, an interrupt's, or, for a file
    the workstation refused, as a full disk does, one that says so."""
    if isinstance(error, Stop):
        return error
    if isinstance(error, KeyboardInterrupt):
        return Stop("failed", "Interrupted.", reason="interrupted")
    file = f" {error.filename} couldn't be written." if error.filename else ""
    if error.errno == errno.ENOSPC:
        return failed(f"The disk is full.{file} Free some space, then run the command again.")
    return failed(f"{error.strerror or error}{f': {error.filename}' if error.filename else ''}.")


def naming(message: str, command: str | None) -> str:
    """A stop's message ending with the command a person runs, such as a sign-in to renew, when
    it doesn't name it already."""
    if not command or command in message:
        return message
    return f"{message.rstrip()} Run `{command}`."


def waiting(message: str, command: str | None = None) -> Stop:
    """A stop that waits on something outside the command; ``command`` is one a person runs
    before the wait can end, such as a sign-in to renew, which the message names too."""
    message = naming(message, command)
    waits: dict[str, object] = {
        "message": message,
        "actions": [],
        "command": command,
        "running": [],
    }
    return Stop("waiting", message, waiting=waits)


@dataclass
class Result:
    """What a command ends with, for the screen and for `--json`."""

    command: str
    status: str = NO_CHANGES
    message: str | None = None
    detail: dict = field(default_factory=dict)
    left: tuple[Left, ...] = ()

    @classmethod
    def stopped(
        cls, command: str, stop: Stop, detail: dict | None = None, *, entry: str | None = None
    ) -> Result:
        """The result of a command a stop ended, at ``entry`` when it stopped at a step;
        ``detail``, when given, replaces the stop's own."""
        return cls(
            command,
            stop.ends,
            stop.message,
            dict(stop.detail) if detail is None else detail,
            stop.left(entry),
        )

    @property
    def code(self) -> int:
        return EXIT_CODES[self.status]

    def describe(self) -> dict:
        return {
            "event": "result",
            "schema_version": 2,
            "command": self.command,
            "status": self.status,
            "message": self.message,
            "left": [item.describe() for item in self.left],
            **self.detail,
        }
