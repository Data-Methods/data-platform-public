"""What dp-instance writes on a pull request: its description, and the plan in a comment of
its own, with what keeps another's words inert in each and how each fits.

Commit subjects, a component's words and paths were written elsewhere, so each is in a code block
or a code span, where a mention, a reference, HTML or a keyword such as `closes` does nothing and
can't end its block.

What doesn't fit is cut in order, a line saying so: in a comment, the plan's end, then the merged
list's; in a description, the files restored. The pull requests and what a reviewer does are never
cut.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from . import running

# The comment's marker, which starts it, and its plan's heading.
PLAN_START = "<!-- dp-instance plan -->"
PLAN_HEADING = "Plan of the whole platform:"
RESTORED = "Files restored over an edit:"
NO_ROOM = f"{PLAN_HEADING} no room for it here."
# How a branch's pull requests merge.
TOGETHER = "Merge them together, once every one is approved."
# GitHub takes about 65,536 characters, counted as UTF-16 units; this leaves a margin.
LIMIT = 64_000


def size(text: str) -> int:
    """A text's length as GitHub counts it, in UTF-16 units."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _fence(text: str, least: int) -> str:
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    return "`" * max(longest + 1, least)


def _quoted(text: str) -> str:
    # dp-instance finds its own comment by its marker, which another's words never hold.
    return text.replace("<!--", "<!-")


def span(text: str) -> str:
    """Another's words on a line, in a code span."""
    said = _quoted(" ".join(text.split()))
    fence = _fence(said, 1)
    pad = " " if "`" in said or not said else ""
    return f"{fence}{pad}{said}{pad}{fence}"


def block(lines: Sequence[str]) -> str:
    """Another's words on lines of their own, in a code block."""
    said = _quoted("\n".join(lines))
    fence = _fence(said, 3)
    return f"{fence}text\n{said}\n{fence}"


def most(count: int, fits: Callable[[int], bool]) -> int | None:
    """The most of ``count`` lines that fit, None when even none do."""
    if not fits(0):
        return None
    low, high = 0, count
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if fits(middle) else (low, middle - 1)
    return low


def listed(lines: Sequence[str], kept: int) -> str:
    """The first ``kept`` lines in a code block, and how many more facts there are."""
    count = sum(line.startswith("- ") for line in lines[kept:])
    more = [f"- and {count} more"] if count else []
    return block([*lines[:kept], *more])


def cut(command: str) -> str:
    """What ends a plan cut to fit, naming the command that shows the rest."""
    return f"The rest of the plan doesn't fit here: `{command}` shows it."


def _section(
    report: Sequence[str], kept: int, merged: Sequence[str], shown: int, command: str
) -> str:
    """The plan, with ``kept`` lines of the report and ``shown`` merged commits."""
    above = f"{running.MERGED}\n\n{listed(merged, shown)}\n\n" if merged else ""
    if not kept:
        return f"{above}{NO_ROOM}"
    rest = f"\n\n{cut(command)}" if kept < len(report) else ""
    return f"{above}{PLAN_HEADING}\n\n{block(report[:kept])}{rest}"


def comment(
    report: str,
    merged: running.Merged,
    said: str,
    command: str,
    pulls: Sequence[str],
    own: str,
    planned: Sequence[str],
    notes: Sequence[str] = (),
    sources: Sequence[str] = (),
) -> str | None:
    """The comment holding the plan of ``said`` on its pull request at ``own``: the marker, the
    commit planned in each repository, ``planned``, any ``notes`` on it, the templates the target
    takes at a source, ``sources``, the target's or branch's
    pull requests, ``pulls``, what is merged and not applied, then the plan's ``report``, cut to
    fit with ``command`` naming the rest; None when even those leave no room for it."""
    head = [
        PLAN_START,
        f"Plan of {span(said)}, each other repository at main.",
        *planned,
        *notes,
        *(["", "Template sources:", "", *(f"- {item}" for item in sources)] if sources else []),
        "",
        f"Its pull requests. {TOGETHER.rstrip('.')}:",
        *(f"- {url}{' (this one)' if url == own else ''}" for url in pulls),
        "",
        "",
    ]
    above = "\n".join(head)
    lines = report.split("\n")
    shown = [line.plain for line in merged.lines()]
    room = LIMIT - size(above) - 1

    def fits(kept: int, listed: int) -> bool:
        return size(_section(lines, kept, shown, listed, command)) <= room

    kept = most(len(lines), lambda count: fits(count, len(shown)))
    if kept is not None:
        return f"{above}{_section(lines, kept, shown, len(shown), command)}\n"
    listed = most(len(shown), lambda count: fits(0, count))
    return f"{above}{_section(lines, 0, shown, listed, command)}\n" if listed is not None else None


def composed(what: Sequence[str], rest: Sequence[str], restored: Sequence[str]) -> str:
    """A whole description: ``what`` the change is, the ``rest``, then the files ``restored``,
    cut to fit."""

    def body(named: int) -> str:
        more = [f"- and {len(restored) - named} more"] if named < len(restored) else []
        files = ["", RESTORED, *restored[:named], *more] if restored else []
        return "\n".join([*what, "", *rest, *files, ""])

    named = most(len(restored), lambda count: size(body(count)) <= LIMIT)
    return body(named or 0)
