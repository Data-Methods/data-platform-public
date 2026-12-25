"""The question at a step that ended on a sign-in to renew: renew it in another terminal, then
retry the step or stop.

It is asked at a terminal only, with `--auto-approve` too; without one, or with `--json`, the
run ends at the sign-in as it always has. Each question is kept in the run's record under
`sign_ins`, a step each, saved when asked and when answered, so the record shows how long a
renewal took.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.text import Text

from ..outcome import SignIn, naming
from ..record import Record, now
from ..screen import Block, Screen

# The answers, and what replaces them once `r` is pressed, so the screen reads as what happened.
RETRY = [("r", "retry"), ("q", "stop")]
RETRYING = "retrying..."
# What each answer is kept as in the run's record.
RETRIED = "retry"
STOPPED = "stop"
INTERRUPTED = "interrupted"
SIGN_INS = "sign_ins"


def asks(screen: Screen, sign_in: SignIn | None) -> bool:
    """Whether a step that ended so is asked about: it ended on a sign-in, at a terminal."""
    return sign_in is not None and screen.interactive


def say(block: Block, message: str | None, sign_in: SignIn | None) -> None:
    """Show below a step's line its message, which names what to run."""
    said = naming(message or "it said nothing", sign_in.command if sign_in is not None else None)
    block.say(Text(said, style="orange1"))


def ask(screen: Screen, record: Record, steps: Sequence[tuple[str, str | None]]) -> str:
    """Ask once about the steps, each `(step, message)`, just shown: `retry`, `stop`, or
    `interrupted` for Ctrl-C."""
    entries = [
        {"step": step, "message": message, "asked": now(), "answered": None, "answer": None}
        for step, message in steps
    ]
    record.data.setdefault(SIGN_INS, []).extend(entries)
    record.save()
    which = "the step" if len(entries) == 1 else "these steps"
    try:
        key = screen.choose(
            RETRY,
            f"Renew the sign-in in another terminal, then retry {which}.",
            becomes={"r": RETRYING},
        )
        answer = RETRIED if key == "r" else STOPPED
    except KeyboardInterrupt:
        answer = INTERRUPTED
    for entry in entries:
        entry.update(answered=now(), answer=answer)
    record.save()
    return answer
