"""One screen for every run: a header, the command's work, then its ending.

The header is the instance, what the platform runs and, for a command that works on a change, what
it works on, a line each. A list is a heading, its lines and a blank line; a name's facts are `- `
lines below it. At a terminal one spinner shows while the command works; a step's live block takes
its place while the step runs, and each step prints once, when it ends: its name, how it ended and
its time on one line, with any fact that needs reading below. A blank line comes before every
block, a prompt and the live line included. A step's text and its `step` event come from one
`Block`; the event holds every labelled fact the block records, shown or not. A command ends with a
sentence saying how it ended, then its run record and the command's time. Colour is only for
meaning: green done, yellow a change, orange an external handoff, red a failure or what blocks.
Every time is wall time, with the time a prompt waits for an answer kept apart. With `--json`, stdout carries one JSON event per
line and the person's lines go to stderr, plain. Without a terminal the output is plain, every
prompt is a stop, and a line says what is under way whenever nothing has printed for
`STILL_AFTER` seconds. Every line printed is also saved in the run's log.
"""

from __future__ import annotations

import json
import re
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import IO, Any, cast

from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.control import Control
from rich.live import Live
from rich.live_render import LiveRender
from rich.prompt import Prompt
from rich.segment import ControlType, Segment
from rich.spinner import Spinner
from rich.style import Style
from rich.text import Text

from . import clock, keys
from .outcome import CHANGES, ERROR, NO_CHANGES, WAITING_FOR

LABEL = "bold deep_sky_blue1"
# The heading of the outside work a run waits on, one line each below it.
WAITING_ON = "Waiting on:"
LABEL_STYLES = {
    WAITING_ON: "bold orange1",
    "Problem:": "bold red",
}
# Outcome words, grouped by colour. They include a step's endings, `no-changes`, `changes`,
# `deferred`, `blocked` and `error`, a check's, `passed` and `not-used`, and the words a check
# that didn't pass is shown in, which say whether it blocks. The screen says them in plain words
# (`said`).
DONE = (
    "applied",
    "no change",
    "no-changes",
    "passed",
    "passed (waived)",
    "converged",
    "complete",
    "standing by",
)
CHANGE = ("change", "changes", "deferred", "stopped", "pending")
WAITING = (*WAITING_FOR.values(), "not passed, non-blocking")
FAILURE = (
    "failed",
    "blocked",
    "not passed, blocking",
    "error",
    "unapplied",
    "not converged",
    "not verified",
    "interrupted",
)
UNDER_WAY = ("planning", "applying", "checking")
# The colour of a command's ending sentence, by its result status.
ENDING_STYLES = {NO_CHANGES: "bold green", CHANGES: "bold yellow", ERROR: "bold red"}
# What the spinner says while the command works with nothing else showing.
WORKING = "Working"
# Without a terminal, how long nothing prints before a line says the command is alive, in seconds.
STILL_AFTER = 30
# The prefix of a printed line in the run's log.
SAVED = " | "
# The gap between the parts of a line, and the indent of a row below the line it belongs to.
GAP = "   "
INDENT = "  "


def duration(seconds: float) -> str:
    """A time as a person reads it, the same in every tool: 4.2s, 1m 50s or 1h 2m 5s."""
    if round(seconds, 1) < 60:
        return f"{seconds:.1f}s"
    hours, rest = divmod(round(seconds), 3600)
    minutes, rest = divmod(rest, 60)
    return f"{hours}h {minutes}m {rest}s" if hours else f"{minutes}m {rest}s"


def outcome_style(outcome: str) -> str:
    if outcome in DONE:
        return "green"
    if outcome in CHANGE:
        return "yellow"
    if outcome in WAITING:
        return "orange1"
    if outcome in FAILURE:
        return "red"
    return "cyan" if outcome in UNDER_WAY else ""


class Line:
    """A line of its own: an optional coloured label, then the value."""

    def __init__(self, text: str | Text, label: str = "", style: str | None = None):
        self.text = text if isinstance(text, Text) else Text(text)
        self.label = label
        self.style = style or LABEL_STYLES.get(label, LABEL)

    @property
    def plain(self) -> str:
        return self.text.plain

    def __rich__(self) -> Text:
        return Text.assemble((f"{self.label} " if self.label else "", self.style), self.text)


def link(text: str, url: str) -> Text:
    """Text that a terminal supporting links makes clickable; any other shows it as it is."""
    return Text(text, style=Style(link=url))


def said(outcome: str) -> str:
    """An outcome in plain words, as the screen says it: `not passed`, not `not-passed`."""
    return outcome.replace("-", " ")


def named_line(
    name: str, outcome: str = "", seconds: float | None = None, *, shown: str | None = None
) -> Text:
    """What a block is, how it ended and its time, on one line; ``shown`` is the words the
    outcome is said in, when they aren't its own."""
    words = shown or said(outcome)
    return Text.assemble(
        (name, "bold"),
        (f"{GAP}{words}" if words else "", outcome_style(shown or outcome)),
        f"{GAP}{duration(seconds)}" if seconds is not None else "",
    )


def grouped(rows: Iterable[tuple[str, str | Text]]) -> list[Text]:
    """Each name on a line of its own, the facts of the rows that follow under it as `- ` lines."""
    lines: list[Text] = []
    last = None
    for name, fact in rows:
        if name != last:
            lines.append(Text(name))
        lines.append(Text.assemble("- ", fact))
        last = name
    return lines


# A cursor-up control as Rich writes it.
CURSOR_UP = re.compile(r"\x1b\[(\d*)A")


class Counted:
    """A terminal's output that counts the rows the cursor is below the command's first line.

    Each line ended moves it down a row and each cursor-up control moves it up. A terminal's rows
    are at least that many, however it wraps them, so a redraw that moves up no further never
    reaches the prompt the command was typed at.
    """

    def __init__(self, stream: IO[str]):
        self.stream = stream
        self.rows = 0

    def write(self, text: str) -> int:
        up = sum(int(found or 1) for found in CURSOR_UP.findall(text))
        self.rows = max(self.rows + text.count("\n") - up, 0)
        return self.stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


class Reflowed(LiveRender):
    """A live block's render that erases cleanly after the window narrows.

    The terminal rewraps the lines already drawn, so they take more rows. Keeping each line's
    length lets the next frame erase every row they now take, not only as many as it drew. It
    never moves above the command's first line: while a window is dragged narrower, the width
    can change before the terminal rewraps, and a terminal that doesn't rewrap leaves the rows
    as they were.
    """

    def __init__(self, renderable: RenderableType, console: Console, **options: Any):
        super().__init__(renderable, **options)
        self.console = console
        self.lengths: list[int] = []

    def rows(self) -> int:
        """The rows the last frame takes at the window's width now."""
        width = max(self.console.size.width, 1)
        return sum(max(1, -(-length // width)) for length in self.lengths) or 1

    def ups(self, rows: int) -> int:
        """How many rows up the cursor moves to erase ``rows``, no further than the command's
        first line where the output counts its rows."""
        output = self.console.file
        if isinstance(output, Counted) and not self.direct():
            return min(rows, output.rows)
        return rows

    def direct(self) -> bool:
        """Whether Rich writes to a legacy Windows console's own screen, past the output, which
        then counts nothing; it does so only for the standard output and error."""
        if not self.console.legacy_windows:
            return False
        try:
            return self.console.file.fileno() in (1, 2)
        except (AttributeError, OSError, ValueError):
            return False

    def position_cursor(self) -> Control:
        if self._shape is None:
            return Control()
        return Control(
            ControlType.CARRIAGE_RETURN,
            (ControlType.ERASE_IN_LINE, 2),
            *(
                ((ControlType.CURSOR_UP, 1), (ControlType.ERASE_IN_LINE, 2))
                * self.ups(self.rows() - 1)
            ),
        )

    def restore_cursor(self) -> Control:
        if self._shape is None:
            return Control()
        return Control(
            ControlType.CARRIAGE_RETURN,
            *((ControlType.CURSOR_UP, 1), (ControlType.ERASE_IN_LINE, 2)) * self.ups(self.rows()),
        )

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        # A live render yields only segments.
        segments = cast(list[Segment], list(super().__rich_console__(console, options)))
        self.lengths = [Segment.get_line_length(line) for line in Segment.split_lines(segments)]
        yield from segments


class Redrawn(Live):
    """Rich's live display with a render that redraws cleanly after the window is resized."""

    def __init__(self, renderable: RenderableType, *, console: Console, **options: Any):
        super().__init__(renderable, console=console, **options)
        self._live_render = Reflowed(
            self.get_renderable(), console, vertical_overflow=self.vertical_overflow
        )


class Block:
    """One step's block, updated in place until the step is done. Its time leaves out the time
    a prompt waited for an answer.

    The screen shows its name, how it ended and its time on one line, then each row it says. The
    facts it adds are its event's, which the run's record and `--json` keep, shown or not. A
    block with no name is work with no step of its own, such as the plan pass: while it runs it
    is its spinner's line alone, saying what it does and the footer.
    """

    def __init__(self, name: str, footer: Callable[[], str], **identity: Any):
        self.name = name
        self.footer = footer
        # Fields its event carries that its text doesn't show, such as which entry of the run
        # it is.
        self.identity = identity
        self.detail: dict = {}
        self.outcome = "planning"
        # The words its line says the outcome in, when they aren't the outcome's own, such as
        # whether a check that didn't pass blocks; its event keeps the outcome.
        self.shown: str | None = None
        self.message = ""
        # What work with no step of its own is doing as it runs, asked each time it is drawn.
        self.doing: Callable[[], str] | None = None
        self.lines: list[Line] = []
        self.rows: list[Text] = []
        self.started = time.monotonic()
        self.seconds: float | None = None
        # Seconds a prompt waited for an answer, left out of the step's time.
        self.waited = 0.0
        self.live = True
        self.spinner = Spinner("dots", style="cyan")
        # Whether its line shows its time: not for steps one component call reports together.
        self.timed = True

    def elapsed(self) -> float:
        return (
            self.seconds
            if self.seconds is not None
            else time.monotonic() - self.started - self.waited
        )

    def finish(self, outcome: str, shown: str | None = None) -> None:
        self.outcome, self.shown, self.seconds, self.live = (
            outcome,
            shown,
            time.monotonic() - self.started - self.waited,
            False,
        )

    def add(self, label: str, text: str | Text, style: str | None = None) -> Line:
        """Record a labelled fact in the step's event."""
        line = Line(text, label, style)
        self.lines.append(line)
        return line

    def say(self, *rows: Text) -> None:
        """Show each row below the block's line, as one of its facts."""
        self.rows.extend(Text.assemble("- ", row) for row in rows)

    def renderables(self) -> list[RenderableType]:
        if not self.name:
            return [self.spinning()] if self.live else []
        parts: list[RenderableType] = [
            named_line(
                self.name, self.outcome, self.elapsed() if self.timed else None, shown=self.shown
            ),
            *self.rows,
        ]
        if self.live:
            if self.message:
                parts.append(Text(self.message, style="cyan"))
            parts.append(self.spinning())
        return parts

    def said(self) -> str:
        """What the block says it is doing: its message, else what its work is doing."""
        return self.message or (self.doing() if self.doing is not None else "")

    def spinning(self) -> Text:
        """The spinner's line: what work with no step of its own does, then the footer."""
        # A spinner with no text renders as Text.
        frame = cast(Text, self.spinner.render(time.monotonic()))
        said = self.said()
        doing = (f"{said}{GAP}", "cyan") if said and not self.name else ""
        return Text.assemble(frame, " ", doing, (self.footer(), "italic"))

    def details(self) -> list[list[str]]:
        return [[line.label, line.plain] for line in self.lines]

    def event(self) -> dict:
        """The step's `--json` event, holding every labelled fact it records."""
        return {
            "event": "step",
            **self.identity,
            "outcome": self.outcome,
            "seconds": round(self.elapsed(), 1),
            **{key: value for key, value in self.detail.items() if value not in (None, [], {})},
            **({"details": self.details()} if self.lines else {}),
        }

    def running(self) -> tuple[Text, dict]:
        """The step while it's under way, as a line and as a `running` event, with the
        component's latest line."""
        said = self.said()
        if not self.name:
            # A step being planned names itself; anything else is still working at what it says.
            planning = "" if self.message else said
            line = Text.assemble(
                (planning or "still working", "cyan"),
                f"{GAP}{self.message}" if self.message else "",
                f"{GAP}{self.footer()}",
            )
        else:
            line = Text.assemble(
                named_line(self.name, self.outcome, self.elapsed()),
                f"{GAP}{self.footer()}",
                (f"{GAP}{self.message}" if self.message else "", "cyan"),
            )
        event = {
            "event": "running",
            **self.identity,
            "outcome": self.outcome,
            "seconds": round(self.elapsed(), 1),
            **({"message": said} if said else {}),
        }
        return line, event

    def __rich__(self) -> Group:
        return Group(*self.renderables())


class Spaced:
    """A live line, the spinner's or a block's, apart from what printed before it by a blank
    line, as every block is; the blank is left out when the line printed last is blank."""

    def __init__(self, screen: Screen, renderable: RenderableType):
        self.screen = screen
        self.renderable = renderable

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        if not self.screen.after_blank:
            yield Text("")
        yield self.renderable


class Screen:
    def __init__(self, *, json_mode: bool, interactive: bool):
        self.json = json_mode
        self.interactive = interactive and not json_mode
        if self.interactive:
            # The width is read again at every draw, so a live block fits a resized window.
            self.console = Console(file=cast(IO[str], Counted(sys.stdout)), highlight=False)
        else:
            self.console = Console(
                file=sys.stderr if json_mode else sys.stdout,
                no_color=True,
                highlight=False,
                soft_wrap=True,
                emoji=False,
                force_terminal=False,
            )
        self._blanks = 0
        # The command's finished parts with their seconds, and the one under way with its start,
        # the time waited by then, and whether it is reading before the command's first part.
        self.started = time.monotonic()
        self.parts: dict[str, float] = {}
        self._part: tuple[str, float, float, bool] | None = None
        # The time the command's prompts waited for a person's answer.
        self.waited = 0.0
        # Which parts of the header have shown, and the run record the ending names.
        self._opened = False
        # Each checkout behind `main` on GitHub, which the header names under its first lines.
        self.stale: list[str] = []
        self._works_on = False
        # Whether the header's first part was printed last, so what the command works on follows it.
        self._header_last = False
        # Whether a section was printed last, so a blank line comes before the next line.
        self._section_last = False
        self._record: str | None = None
        # The spinner while the command works with nothing else showing, and what it says.
        self._status: Redrawn | None = None
        self._spinner = Spinner("dots", style="cyan")
        self._said = WORKING
        # Without a terminal: the block under way, when anything last printed, and the watch
        # that says the command is alive. The lock lets one line print at a time.
        self._under_way: Block | None = None
        self._printed = clock.monotonic()
        self._watching: threading.Event | None = None
        self._lock = threading.RLock()
        # Where each printed line is saved once the command has a run, and the lines before it.
        self._save: Callable[[str], None] | None = None
        self._unsaved: list[str] = []

    # Timing -----------------------------------------------------------------------------

    def begin(self, title: str, *, reading: bool = False) -> None:
        """Start a part of the command, which its result times, ending the one under way."""
        self.end()
        self._part = (title, time.monotonic(), self.waited, reading)

    @contextmanager
    def timed(self, title: str) -> Iterator[None]:
        """Time a piece of the part under way as a part of its own, which the result gives beside
        it, without the time its prompts waited for an answer."""
        started, waited = time.monotonic(), self.waited
        try:
            yield
        finally:
            self.ended(title, time.monotonic() - started - (self.waited - waited))

    def reading(self, title: str) -> None:
        """Start a part for what the command reads before its first, with the spinner saying
        so; it ends when the reading does."""
        self.begin(title, reading=True)
        self.working(title)

    def working(self, title: str | None = None) -> None:
        """Show the spinner, saying ``title`` when given; without a terminal, start the watch
        instead."""
        if not self.interactive:
            self._said = title or self._said
            self._watch()
            return
        if self._status is None:
            self._said = title or WORKING
            self._spinner = Spinner("dots", text=Text(self._said), style="cyan")
            self._status = Redrawn(
                Spaced(self, self._spinner),
                console=self.console,
                refresh_per_second=12.5,
                transient=True,
            )
            self._status.start()
        elif title is not None:
            self._said = title
            self._spinner.update(text=Text(title))

    @contextmanager
    def busy(self, title: str) -> Iterator[None]:
        """Show the spinner saying ``title`` while the work inside runs, then put it back as it
        was."""
        before = self._said if self._status is not None or not self.interactive else None
        self.working(title)
        try:
            yield
        finally:
            if before is not None:
                self.working(before)
            else:
                self._stop()

    def _stop(self) -> None:
        """Stop the spinner."""
        if self._status is not None:
            self._status.stop()
            self._status = None

    def _watch(self) -> None:
        """Without a terminal, start saying the command is alive whenever nothing has printed
        for `STILL_AFTER` seconds, until it closes."""
        if self._watching is not None:
            return
        self._watching = closed = threading.Event()

        def watch() -> None:
            try:
                while not clock.wait(closed, 1):
                    with self._lock:
                        if not closed.is_set() and clock.monotonic() - self._printed >= STILL_AFTER:
                            self.still()
            except (OSError, ValueError):
                # Once the output is closed a line can't print, so the watch ends.
                return

        threading.Thread(target=watch, name="dp-instance still alive", daemon=True).start()

    def still(self) -> None:
        """Print a line saying what is under way.

        That is the step running, or what the command last said it is doing.
        """
        block = self._under_way
        if block is not None:
            line, event = block.running()
        else:
            seconds = time.monotonic() - self.started
            line = Text.assemble(
                ("still working", "cyan"), f"   {self._said}   {duration(seconds)}"
            )
            event = {"event": "running", "doing": self._said, "seconds": round(seconds, 1)}
        with self._lock:
            self._write(line)
        self.emit(event)

    def close(self) -> None:
        """Stop the watch, as the command is over."""
        if self._watching is not None:
            self._watching.set()
            self._watching = None

    def save_to(self, save: Callable[[str], None]) -> None:
        """Save every printed line with ``save``, the run's log, starting with those printed
        before the command had a run."""
        with self._lock:
            self._save = save
            for line in self._unsaved:
                save(line)
            self._unsaved = []

    def save(self, line: str) -> None:
        """Save a line something else showed, such as a retry's on stderr, with those printed."""
        with self._lock:
            self._saved(line)

    def _saved(self, part: RenderableType) -> None:
        text = part.__rich__() if isinstance(part, Line) else part
        for line in (text.plain if isinstance(text, Text) else str(text)).split("\n"):
            saved = f"{SAVED}{line}".rstrip()
            if self._save is not None:
                self._save(saved)
            else:
                self._unsaved.append(saved)

    def read(self) -> None:
        """End the reading: stop the spinner and end its unshown part."""
        self._stop()
        if not self.interactive:
            self._said = WORKING
        if self._part is not None and self._part[3]:
            self.end()

    def end(self, steps: int | None = None) -> None:
        """End the part under way, if any, timing it without the time its prompts waited for an
        answer."""
        if self._part is not None:
            title, started, waited, _ = self._part
            self._part = None
            self.ended(title, time.monotonic() - started - (self.waited - waited), steps=steps)

    def waiting(self, started: float) -> float:
        """Count the time since ``started`` as waiting for an answer, and return it."""
        seconds = time.monotonic() - started
        self.waited += seconds
        return seconds

    def ended(self, title: str, seconds: float, *, steps: int | None = None, **fields: Any) -> None:
        """Record a finished part of the command: its event and its time, which the result
        gives; the screen shows only the command's time."""
        self.parts[title] = round(seconds, 1)
        self.emit(
            {
                "event": "part",
                **fields,
                "part": title,
                **({"steps": steps} if steps is not None else {}),
                "seconds": round(seconds, 1),
            }
        )

    def total(self) -> dict:
        """End the part under way, print the run record the command keeps and its wall time, and
        return the times its result gives."""
        self.read()
        self.end()
        seconds = time.monotonic() - self.started
        waited = round(self.waited, 1)
        if self._record is not None:
            self.blank()
            self.print(Text(f"Run record: {self._record}", style="italic"))
            self.print(Text(f"Time: {duration(seconds)}", style="italic"))
        return {
            "seconds": round(seconds, 1),
            "parts": dict(self.parts),
            **({"waiting": waited} if waited else {}),
        }

    # Output -----------------------------------------------------------------------------

    def emit(self, event: dict) -> None:
        if self.json:
            with self._lock:
                sys.stdout.write(json.dumps(event, sort_keys=True) + "\n")
                sys.stdout.flush()

    def print(self, *parts: RenderableType) -> None:
        """Print lines for good, unwrapped, so the terminal wraps them and nothing is cut. Only
        a live block, which is redrawn, is wrapped to the window's width."""
        with self._lock:
            for part in parts:
                self._write(part)

    def _write(self, part: RenderableType) -> None:
        if self._section_last:
            self.blank()
        self.console.print(part, soft_wrap=True)
        self._saved(part)
        self._blanks = 0
        self._header_last = False
        self._printed = clock.monotonic()

    @property
    def after_blank(self) -> bool:
        """Whether the line printed last is blank."""
        return self._blanks > 0

    def blank(self, count: int = 1) -> None:
        """Leave ``count`` blank lines, counting any just printed, so gaps never stack."""
        with self._lock:
            for _ in range(count - self._blanks):
                self.console.print()
                self._saved("")
            self._blanks = max(count, self._blanks)
            self._section_last = False

    def labelled(self, label: str, text: str | Text, style: str | None = None) -> None:
        self.print(Line(text, label, style))

    def aligned_labels(self, rows: Sequence[tuple[str, str | Text]]) -> None:
        """Labelled lines, each value starting where the longest label ends."""
        width = max((len(label) for label, _ in rows), default=0)
        for label, text in rows:
            self.print(Line(text, label.ljust(width), LABEL_STYLES.get(label)))

    def header(self, *first: str, works_on: str = "") -> None:
        """Print the command's opening below a blank line, apart from the command typed: ``first``,
        such as the instance and what the platform runs, a line each, then what the command works
        on, when it works on a change, and a blank line. Each shows once, so a command that asks what
        to work on first says it once it knows, below a blank line."""
        if first and not self._opened:
            self._opened = True
            self.blank()
            self.print(Text(first[0], style="bold"), *(Text(part) for part in first[1:]))
            for line in self.stale:
                self.print(Text(line, style="orange1"))
            self._header_last = True
        if works_on and not self._works_on:
            self._works_on = True
            if not self._header_last:
                self.blank()
            self.print(Text(works_on))
            self.blank()

    def stage(self, title: str) -> None:
        """A part's heading, and the spinner while the part sets up, until its first step shows."""
        self.blank()
        self.print(Text(title, style="bold underline"))
        self.blank()
        self.working()

    def note(self, text: str, style: str = "") -> None:
        self.print(Text(text, style=style))

    def wrapped(self, text: str) -> list[str]:
        """A fact as lines that fit the window, broken between words; a word longer than the
        window stays whole."""
        return textwrap.wrap(
            text,
            width=max(self.console.width, 20),
            initial_indent="- ",
            subsequent_indent=INDENT,
            break_long_words=False,
            break_on_hyphens=False,
        )

    def lines(self, lines: Iterable[Text]) -> None:
        """Print each line, an empty one as a gap that never stacks."""
        for line in lines:
            if line.plain:
                self.print(line)
            else:
                self.blank()

    def section(self, title: str, lines: Iterable[Text], style: str | None = None) -> None:
        """Print a heading and its lines, apart from what comes before and after; nothing without
        a line."""
        if found := list(lines):
            self.blank()
            self.print(Text(title, style=style or LABEL_STYLES.get(title, LABEL)))
            self.lines(found)
            self._section_last = True

    # Blocks -----------------------------------------------------------------------------

    def run_live[**P, T](
        self, block: Block, work: Callable[P, T], *arguments: P.args, **keywords: P.kwargs
    ) -> T:
        """Run ``work`` while the block shows live in the spinner's place, at a terminal."""
        self.read()
        if not self.interactive:
            # Nothing redraws, so the watch reports the block while nothing prints.
            self._under_way = block
            try:
                return work(*arguments, **keywords)
            finally:
                self._under_way = None
        try:
            with Redrawn(
                Spaced(self, block), console=self.console, refresh_per_second=8, transient=True
            ):
                return work(*arguments, **keywords)
        finally:
            self.working()

    def show(self, block: Block) -> None:
        """Print a block as it ended, apart from the one before: its line, then its rows."""
        self.blank()
        for part in block.renderables():
            self.print(part)

    def choose(
        self,
        choices: list[tuple[str, str]],
        prompt: str = "",
        *,
        becomes: dict[str, str] | None = None,
    ) -> str:
        """A keypress outside a block, such as setup's question before it writes the map: the
        question on its line, then its answers on a line of their own.

        ``becomes`` names, by key, the line that replaces the answers' once that key is pressed,
        such as `retrying...`, so the scrollback reads as what happened.
        """
        self.read()
        parts: list[str | tuple[str, str]] = []
        for key, label in choices:
            parts += [(key, "bold"), f" {label}    "]
        self.blank()
        if prompt:
            self.print(Text(prompt))
        self.print(Text.assemble(*parts))

        def replaced(key: str) -> None:
            line = (becomes or {}).get(key)
            if line is None:
                return
            # The cursor is on the line below the answers, which no keypress echoes.
            self.console.control(
                Control((ControlType.CURSOR_UP, 1), (ControlType.ERASE_IN_LINE, 2))
            )
            self.print(Text(line, style="cyan"))

        return self._answered(
            lambda: keys.choose("".join(key for key, _ in choices)), then=replaced
        )

    def menu(self, title: str, choices: list[tuple[str, str]]) -> str:
        """A keypress among choices, one a line, under what's being asked."""
        self.read()
        self.blank()
        self.print(Text(title, style="bold"))
        for key, label in choices:
            self.print(Text.assemble("  ", (key, "bold"), f"  {label}"))
        return self._answered(lambda: keys.choose("".join(key for key, _ in choices)))

    def secret(self, label: str) -> str:
        """A hidden prompt: what's typed is never shown."""
        return self._ask(label, hidden=True)

    def text(self, label: str) -> str:
        """A prompt that shows what's typed: a file's path, or a value that isn't secret."""
        return self._ask(label, hidden=False)

    def _ask(self, label: str, *, hidden: bool) -> str:
        self.read()
        self.blank()
        value = self._answered(
            lambda: Prompt.ask(Text(label, style=LABEL), console=self.console, password=hidden)
        )
        self._blanks = 0
        return value

    def _answered(
        self, question: Callable[[], str], then: Callable[[str], None] | None = None
    ) -> str:
        """A person's answer to ``question``, with the wait counted apart from working time;
        ``then`` runs with the answer before the spinner comes back."""
        started = time.monotonic()
        try:
            answer = question()
        finally:
            self.waiting(started)
        if then is not None:
            then(answer)
        self.working()
        return answer

    # Endings ----------------------------------------------------------------------------

    def ending(self, status: str, message: str) -> None:
        """How the command ended, in a sentence coloured by its result status."""
        self.blank()
        self.print(Text(message, style=ENDING_STYLES[status]))

    def run_record(self, record: str) -> None:
        """Name the run record the command ends with, above its time."""
        self._record = record
