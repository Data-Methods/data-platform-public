"""A pull request's description: what keeps another's words inert in it, and how it fits.

Commit subjects, a component's words and paths were written elsewhere, so each is in a code block
or a code span, where a mention, a reference, HTML or a keyword such as `closes` does nothing and
can't end its block.

What doesn't fit is cut in order, a line saying so: the plan's end, then the merged list's, then the
commits', then that of the files restored. The pull requests and what a reviewer does are never cut.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Sequence

from . import running

# The plan's markers, its heading, and what stands in for it.
PLAN_START = "<!-- dp-instance plan -->"
PLAN_END = "<!-- /dp-instance plan -->"
PLAN_HEADING = "Plan of the whole platform:"
NOT_PLANNED = (
    f"{PLAN_HEADING} not planned. `dp-instance plan --open --update-pull-requests` plans this change "
    "and writes its plan here."
)
CUT = "The rest of the plan doesn't fit here: `dp-instance plan --open` shows it."
RESTORED = "Files restored over an edit:"
NO_ROOM = f"{PLAN_HEADING} no room for it here."
# GitHub takes about 65,536 characters, counted as UTF-16 units; this leaves a margin.
LIMIT = 64_000


def size(text: str) -> int:
    """A text's length as GitHub counts it, in UTF-16 units."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _fence(text: str, least: int) -> str:
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    return "`" * max(longest + 1, least)


def _quoted(text: str) -> str:
    # dp-instance finds its own markers in a description wherever they are.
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


def _section(report: Sequence[str] | None, kept: int, merged: Sequence[str], shown: int) -> str:
    """What the markers hold, with ``kept`` lines of the report and ``shown`` merged commits."""
    above = f"{running.MERGED}\n\n{listed(merged, shown)}\n\n" if merged else ""
    if report is None:
        return f"{above}{NOT_PLANNED}"
    if not kept:
        return f"{above}{NO_ROOM}"
    cut = f"\n\n{CUT}" if kept < len(report) else ""
    return f"{above}{PLAN_HEADING}\n\n{block(report[:kept])}{cut}"


def _fitted(report: Sequence[str] | None, merged: Sequence[str], room: int) -> str:
    """What the markers hold in ``room``, the report's end cut first, then the merged list's."""
    lines = len(report) if report is not None else 0
    kept = most(lines, lambda count: size(_section(report, count, merged, len(merged))) <= room)
    if kept is not None:
        return _section(report, kept, merged, len(merged))
    shown = most(len(merged), lambda count: size(_section(report, 0, merged, count)) <= room)
    return _section(report, 0, merged, shown) if shown is not None else NO_ROOM


def with_plan(
    body: str, report: str | None, merged: running.Merged = running.NOTHING
) -> str | None:
    """A description with what is merged and not applied, then the plan's ``report``, or that it
    isn't planned, between its markers, the rest unchanged; None when the rest leaves no room.

    With no markers, the section is added at the end. The section runs from the last start
    marker before the first end marker to that end marker.
    """
    end = body.find(PLAN_END)
    start = body.rfind(PLAN_START, 0, end) if end != -1 else -1
    if start != -1:
        before, after = body[:start], body[end + len(PLAN_END) :]
    else:
        gap = "" if not body else ("\n" if body.endswith("\n") else "\n\n")
        before, after = f"{body}{gap}", "\n"
    around = size(f"{before}{PLAN_START}\n\n{PLAN_END}{after}")
    lines = [line.plain for line in merged.lines()]
    section = _fitted(
        report.split("\n") if report is not None else None, lines, max(LIMIT - around, 0)
    )
    found = f"{before}{PLAN_START}\n{section}\n{PLAN_END}{after}"
    return found if size(found) <= max(LIMIT, size(body)) else None


def said_restored(body: str) -> list[str]:
    """The lines of a description's list of files restored, as `composed` wrote them."""
    lines = body.split("\n")
    if RESTORED not in lines:
        return []
    after = lines[lines.index(RESTORED) + 1 :]
    return list(itertools.takewhile(lambda line: line.startswith("- "), after))


def composed(
    what: Sequence[str],
    commits: Sequence[str],
    rest: Sequence[str],
    restored: Sequence[str],
    report: str | None,
    merged: running.Merged,
) -> str:
    """A whole description: ``what`` the change is, its ``commits``, when it is told by them, the
    ``rest``, the files ``restored``, then the plan. The commits are cut only once the plan and the
    merged list are, and the files restored only once the commits are."""

    def body(shown: int, named: int) -> str:
        told = [listed(commits, shown), ""] if commits else [""]
        more = [f"- and {len(restored) - named} more"] if named < len(restored) else []
        files = ["", RESTORED, *restored[:named], *more] if restored else []
        return "\n".join([*what, *told, *rest, *files, ""])

    least = size(f"\n{PLAN_START}\n{NO_ROOM}\n{PLAN_END}\n")

    def fits(shown: int, named: int) -> bool:
        return size(body(shown, named)) + least <= LIMIT

    shown = most(len(commits), lambda count: fits(count, len(restored)))
    named = len(restored) if shown is not None else most(len(restored), lambda n: fits(0, n))
    found = body(shown or 0, named or 0)
    return with_plan(found, report, merged) or found
