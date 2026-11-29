"""Check files: one per check that ran, item by item.

A check's items are what it looks for, each with who does it, what it needs and what was found.
dp-instance writes `handoffs/<component>/<check>.md` in the run's record: the check's name, when
it ran and its counts, then the items not passed and those passed, each in full. A file never
holds a credential: the engine refuses an item whose values name one.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from rich.text import Text

from .record import now
from .screen import link
from .walk.plan_pass import NOT_PASSED, WAIVED, Planned, named

# Who does an item's work, as a file names it.
RESPONSIBILITIES = {
    "prerequisite": "A prerequisite, done before the platform is deployed.",
    "handoff": "A handoff, done outside the platform by whoever holds the rights.",
    "platform": "The platform's own work.",
}


def path(folder: Path, planned: Planned) -> Path:
    """A check's file in a run's `handoffs/`."""
    return folder / planned.node.component / f"{planned.node.step.name}.md"


def page_link(shown: str, file: Path) -> Text:
    """A check file's path, which opens the file where the terminal can."""
    return link(shown, file.resolve().as_uri())


def counted(planned: Planned) -> str:
    """A check's items counted as its block says them, such as `1 of 4 items not passed`."""
    items = planned.items
    total = len(items)
    noun = "item" if total == 1 else "items"
    failed = sum(item.get("result") == NOT_PASSED for item in items)
    waived = sum(item.get("result") == WAIVED for item in items)
    if failed:
        return f"{failed} of {total} {noun} not passed"
    if waived == total:
        return f"{waived} of {total} {noun} waived"
    said = f"{total - waived} of {total} {noun} passed"
    return f"{said}, {waived} waived" if waived else said


def _needs(item: dict) -> list[tuple[str, str]]:
    return [(str(need.get("label")), str(need.get("value"))) for need in item.get("needs") or ()]


def shared(items: tuple[dict, ...]) -> tuple[str | None, list[tuple[str, str]]]:
    """What every item of a check of more than one says alike: who does it, and each need with
    the same value in all; said once, above the items."""
    if len(items) < 2:
        return None, []
    responsibilities = {str(item.get("responsibility")) for item in items}
    who = responsibilities.pop() if len(responsibilities) == 1 else None
    common = [need for need in _needs(items[0]) if all(need in _needs(item) for item in items[1:])]
    return who, common


def _item(item: dict, who: str | None, common: list[tuple[str, str]]) -> list[str]:
    lines = [f"### {item.get('what')}", ""]
    if item.get("found"):
        lines += [f"Found: {item['found']}", ""]
    if item.get("result") == WAIVED:
        lines += ["Waived: nothing checks it yet.", ""]
    responsibility = RESPONSIBILITIES.get(str(item.get("responsibility")))
    if responsibility and who is None:
        lines += [responsibility, ""]
    needs = [f"- {label}: {value}" for label, value in _needs(item) if (label, value) not in common]
    if needs:
        lines += [*needs, ""]
    return lines


def write(folder: Path, planned: Planned) -> Path | None:
    """Write a check's file, and return it; None for a check that ran no item."""
    if not planned.node.step.check or not planned.items:
        return None
    items = planned.items
    failed = [item for item in items if item.get("result") == NOT_PASSED]
    passed = [item for item in items if item.get("result") != NOT_PASSED]
    noun = "item" if len(items) == 1 else "items"
    lines = [
        f"# {named(planned.node)}",
        "",
        f"Checked {now()}: {len(items)} {noun}, {len(failed)} not passed.",
        "",
    ]
    who, common = shared(items)
    if who is not None or common:
        lines += ["## Every item", ""]
        if who in RESPONSIBILITIES:
            lines += [RESPONSIBILITIES[who], ""]
        if common:
            lines += [*(f"- {label}: {value}" for label, value in common), ""]
    for title, group in (("Not passed", failed), ("Passed", passed)):
        if group:
            lines += [f"## {title}", ""]
            for item in group:
                lines += _item(item, who, common)
    written = path(folder, planned)
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return written


def names(found: Iterable[Planned], url: str) -> bool:
    """Whether any check's item names ``url``, such as an Adoption PR's, in what it is or needs."""
    return any(
        url in str(item.get("what"))
        or any(url in str(need.get("value")) for need in item.get("needs") or ())
        for planned in found
        for item in planned.items
    )
