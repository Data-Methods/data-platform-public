"""The commits `prepare` writes for an upgrade, told from any other on dp-instance's own branch.

Each names, in a trailer, the template commit it was generated from and the patch it was
committed with. A commit whose patch is no longer that one was amended or squashed into, and
isn't dp-instance's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import gitops

TRAILER = "Dp-Instance-Generated"
# A trailer's paragraph, anywhere in the message, since a squash keeps the messages of the commits
# in it; a line quoted among other words isn't one.
NAMED = re.compile(
    rf"(?:\A|\n\n)(?:[\w-]+: .+\n)*{TRAILER}: ([0-9a-f]{{40}}) ([0-9a-f]{{64}})"
    r"(?=(?:\n[\w-]+: .+)*\n*(?:\n\n|\Z))"
)


@dataclass(frozen=True)
class Generated:
    """A generated commit: the template commits it names, and whether it is as it was written."""

    templates: tuple[str, ...]
    unchanged: bool


def trailer(path: Path, template: str) -> str:
    """The trailer of a commit of what is staged, generated from ``template``."""
    tree = gitops.git("write-tree", cwd=path).stdout.strip()
    return f"{TRAILER}: {template} {gitops.patch(path, 'HEAD', tree)}"


def read(path: Path, commits: list[str]) -> dict[str, Generated]:
    """Which of ``commits`` are generated."""
    named = {}
    for commit in commits:
        message = gitops.git("log", "-1", "--format=%B", commit, cwd=path).stdout
        if found := NAMED.findall(message):
            named[commit] = found
    patches = gitops.patches(path, list(named)) if named else {}
    return {
        commit: Generated(
            tuple(template for template, _ in found),
            any(patch == patches[commit] for _, patch in found),
        )
        for commit, found in named.items()
    }
