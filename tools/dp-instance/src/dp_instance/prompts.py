"""Values only a person can supply, given on the command line or asked for at a terminal.

A field is typed into a hidden prompt unless it says it isn't secret, such as an account's
email. A key or certificate is read from a file whose path is typed, or dragged into the terminal
(`readings`). On the command line, any
field may be read from a file, `--file FIELD=PATH`, and a field that isn't secret may be given
as `--value FIELD=VALUE`; a secret one never is, so no secret is left in a shell's history. The
values go to the component as one JSON document on its stdin and stay in memory: never in
arguments, the environment, files or logs.
"""

from __future__ import annotations

import codecs
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

from .outcome import Stop, failed
from .screen import Screen


@dataclass(frozen=True)
class Given:
    """The fields given on the command line: each file's path and each value, by field."""

    files: dict[str, str] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, files: list[tuple[str, str]], values: list[tuple[str, str]]) -> Given:
        """The fields `--file` and `--value` give, refusing a field given more than once."""
        # No message names what was typed, which could be a secret given by mistake.
        names = [name for name, _ in (*files, *values)]
        if len(set(names)) != len(names):
            raise failed("A field is given more than once; nothing was written.")
        return cls(dict(files), dict(values))


def label(field: dict) -> str:
    """A field's prompt: its name, then what to enter and how it's entered."""
    notes = [field["hint"].rstrip(".")] if field.get("hint") else []
    if field.get("file"):
        notes.append("the file's path")
    elif field.get("secret", True):
        notes.append("hidden")
    return f"{field['name']} ({'; '.join(notes)})" if notes else field["name"]


def check(needed: list[dict], given: Given) -> None:
    """Refuse a given field no secret in ``needed`` has, and a secret field given as a value."""
    fields = {item["name"]: item for secret in needed for item in secret.get("fields", [])}
    if any(name not in fields for name in (*given.files, *given.values)):
        raise failed(
            f"A field given isn't one of {_secrets(needed)}'s, which are "
            f"{', '.join(sorted(fields))}; nothing was written."
        )
    secret = sorted(name for name in given.values if fields[name].get("secret", True))
    if secret:
        files = " and ".join(f"--file {name}=PATH" for name in secret)
        raise failed(
            f"{' and '.join(secret)} {'is' if len(secret) == 1 else 'are'} secret, so it takes "
            f"{files}, never --value, which would leave it on the command line; nothing was "
            "written."
        )


def missing(needed: list[dict], given: Given) -> list[str]:
    """Each field of ``needed`` the command line doesn't give, as `<secret> <field>`."""
    return [
        f"{secret['secret']} {item['name']}"
        for secret in needed
        for item in secret.get("fields", [])
        if item["name"] not in given.files and item["name"] not in given.values
    ]


def refuse_missing(left: list[str]) -> Stop:
    """The stop for fields left without a terminal to ask at, naming each."""
    return Stop(
        "values",
        f"No value was given for {' and '.join(left)}: give each with --file FIELD=PATH, or "
        "--value FIELD=VALUE for a field that isn't secret, or run the command at a terminal.",
    )


def supply(screen: Screen, needed: list[dict], given: Given) -> dict[str, dict[str, str]]:
    """Each secret's fields, from the command line or asked for; ``needed`` is a values stop's
    `supply` list."""
    values: dict[str, dict[str, str]] = {}
    for secret in needed:
        name = secret["secret"]
        screen.blank()
        screen.labelled("Secret Name:", Text(name, style="bold"))
        if secret.get("description"):
            screen.labelled("Secret Desc:", secret["description"])
        for item in secret.get("fields", []):
            what = f"{name} {item['name']}"
            if item["name"] in given.values:
                value = given.values[item["name"]]
            elif item["name"] in given.files:
                value = _read(Path(given.files[item["name"]]).expanduser(), what, item)
            elif item.get("file"):
                value = _read(_typed(screen.text(label(item))), what, item)
            elif item.get("secret", True):
                value = screen.secret(label(item))
            else:
                value = screen.text(label(item))
            if not value.strip():
                raise Stop("values", f"No value was given for {what}.")
            values.setdefault(name, {})[item["name"]] = value
    return values


def readings(typed: str, *, windows: bool) -> list[str]:
    """The paths a typed one may name, in the order they are looked for: as it was typed, then as
    a terminal writes a file dragged into it.

    Either quotes may surround it. A macOS or Linux terminal may escape a character with a
    backslash, as a shell reads it; on Windows a backslash separates folders, and Git Bash writes
    `C:` as `/c`.
    """
    typed = typed.strip()
    found = [typed]
    if windows:
        found.append(_unquoted(typed))
        drive = re.fullmatch(r"/([A-Za-z])(/.+)", found[-1])
        if drive:
            found.append(f"{drive[1].upper()}:{drive[2]}")
    else:
        try:
            words = shlex.split(typed)
        except ValueError:
            # Not as a shell reads it, such as a name with an apostrophe or a quote left open.
            words = [typed.strip('"')]
        if len(words) == 1:
            found.append(words[0])
    return found


def _unquoted(typed: str) -> str:
    """A typed Windows path without the quotes around it."""
    if len(typed) > 1 and typed[0] == typed[-1] == "'":
        return typed[1:-1]
    # No Windows name holds a double quote, so one alone is a quote left open.
    return typed.strip('"')


def _typed(typed: str) -> Path:
    """A typed path: the first of its readings that exists, else as it was typed."""
    paths = [os.path.expanduser(item) for item in readings(typed, windows=sys.platform == "win32")]
    return Path(next((path for path in paths if os.path.exists(path)), paths[0]))


def _read(path: Path, what: str, item: dict) -> str:
    """A file's UTF-8 text for a field, without a byte-order mark: a key or certificate whole,
    and for a field typed at a prompt, without the line ending a file's last line has, which
    typing never gives.

    A message names the field, never the path, which could be a secret given by mistake.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        # Windows PowerShell 5.1 writes UTF-16 by default.
        utf16 = path.read_bytes()[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
        said = "is UTF-16: save it as UTF-8" if utf16 else "isn't UTF-8 text"
        raise Stop("values", f"The file given for {what} {said}.") from None
    except OSError:
        raise Stop("values", f"The file given for {what} can't be read.") from None
    return text if item.get("file") else text.removesuffix("\n")


def _secrets(needed: list[dict]) -> str:
    return " or ".join(str(secret["secret"]) for secret in needed)
