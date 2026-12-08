"""`dp-instance vscode`: keep `.dp-instance` out of VS Code's repository list.

VS Code's Source Control lists every Git repository its scan finds, dp-instance's own copies of
the repositories included. The instance folder's workspace settings file names the folders the
scan leaves out, `git.repositoryScanIgnoredFolders`. A workspace's list replaces the user's and
VS Code's default, `node_modules`, so the list written keeps the file's own, or that default, and
adds `.dp-instance`.

VS Code reads the file as JSON with comments; a file with a comment or a trailing comma isn't
rewritten, and the line to add is named instead. A file that is rewritten keeps its other
settings, its indentation, its line endings and any byte order mark, and is replaced whole, so
an interrupted write leaves it as it was.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import record
from .instance import STATE_FOLDER, Instance
from .outcome import CHANGE, CHANGES, NO_CHANGES, Left, Result
from .screen import Screen

SETTINGS = Path(".vscode/settings.json")
SETTING = "git.repositoryScanIgnoredFolders"
DEFAULT = ["node_modules"]
BOM = "﻿"
# The first member's indentation, which the rewritten file keeps.
INDENT = re.compile(r"\s*\{[ \t]*\r?\n([ \t]+)\S")


def vscode(screen: Screen, start: Path) -> Result:
    instance = Instance.find(start)
    screen.header(instance.key)
    path = instance.root / SETTINGS
    shown = SETTINGS.as_posix()
    existed = path.is_file()
    text = ""
    settings: object = {}
    if existed:
        try:
            text = path.read_bytes().decode("utf-8")
            settings = json.loads(text.removeprefix(BOM) or "{}")
        except ValueError:
            settings = None
    if not isinstance(settings, dict):
        line = f'"{SETTING}": {json.dumps([*DEFAULT, STATE_FOLDER])}'
        message = f"{shown} isn't plain JSON, so nothing was written. Add this line to it: {line}"
        return _ended(screen, CHANGES, message, path)
    folders = settings.get(SETTING, DEFAULT)
    if not isinstance(folders, list) or not all(isinstance(item, str) for item in folders):
        message = (
            f"{shown}'s {SETTING} isn't a list of folder names, so nothing was written. Make it "
            f"one that includes {STATE_FOLDER}."
        )
        return _ended(screen, CHANGES, message, path)
    if STATE_FOLDER in folders:
        message = (
            f"{shown} already keeps {STATE_FOLDER} out of VS Code's repository list. "
            "Nothing was written."
        )
        return _ended(screen, NO_CHANGES, message, path)
    settings[SETTING] = [*folders, STATE_FOLDER]
    indent = INDENT.match(text.removeprefix(BOM))
    written = json.dumps(settings, indent=indent.group(1) if indent else 4, ensure_ascii=False)
    newline = "\r\n" if "\r\n" in text else "\n"
    bom = BOM if text.startswith(BOM) else ""
    _replace(path, bom + written.replace("\n", newline) + newline)
    message = (
        f"{'Updated' if existed else 'Wrote'} {shown}: VS Code's repository list leaves out "
        f"{STATE_FOLDER}."
    )
    return _ended(screen, NO_CHANGES, message, path)


def _replace(path: Path, text: str) -> None:
    """Write the file whole through a file beside it, so a reader never sees part of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        temporary.write_bytes(text.encode("utf-8"))
        record.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _ended(screen: Screen, status: str, message: str, path: Path) -> Result:
    screen.ending(status, message)
    left = (Left(None, CHANGE, message),) if status == CHANGES else ()
    return Result("vscode", status, message, {"path": str(path)}, left)
