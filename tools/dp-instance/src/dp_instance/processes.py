"""Running the tools dp-instance relies on: Git, the GitHub CLI, the Azure CLI, OpenSSH and uv.

Every tool runs from an argument list, never a shell, with its output read as UTF-8, so the
same call works on Windows, macOS and Linux. A tool's own TLS, proxy and credential settings
apply. dp-instance's only web requests of its own go to the instance's shared state, in `blobs`.
The instance's template access rules reach Git through `GIT_CONFIG_COUNT` in the environment of
every tool dp-instance starts, and nowhere else.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .outcome import Stop, failed

# Git configuration for every tool dp-instance starts, as (key, value) pairs.
_git_configuration: tuple[tuple[str, str], ...] = ()

# The Windows error code of a program it refuses to start: access denied.
ACCESS_DENIED = 5

# How many component processes plan steps at once, in the plan pass.
STEPS_AT_ONCE = 6


def configure_git(entries: Iterable[tuple[str, str]]) -> None:
    """Pass these Git configuration entries to every tool started from now on, in place of
    any passed before."""
    global _git_configuration
    _git_configuration = tuple(entries)


@dataclass(frozen=True)
class Completed:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def first_error_line(self) -> str:
        for line in (self.stderr or self.stdout).splitlines():
            if line.strip():
                return line.strip()
        return "no output"


def executable(name: str) -> str:
    """The tool's full path."""
    found = shutil.which(name)
    if found is None:
        raise failed(f"{name} was not found on PATH. Install it, then run the command again.")
    return found


def blocked(program: str) -> str:
    """What a message says once Windows has refused to start ``program``."""
    return (
        f"Windows refused to start {program}; a security rule on this machine may be blocking it. See "
        '"When Windows Blocks A Program" in dp-instance\'s README'
    )


def not_started(error: OSError, program: str) -> str:
    """Why ``program`` couldn't start, from the error its start raised."""
    reason = error.strerror or str(error)
    if getattr(error, "winerror", None) != ACCESS_DENIED:
        return reason
    return f"{reason.rstrip('.')}. {blocked(program)}"


def _az_command(*arguments: str) -> list[str]:
    """The argument list that starts the installed Azure CLI with these arguments, without a
    shell."""
    found = executable("az")
    launcher = Path(found)
    if launcher.suffix.lower() not in {".bat", ".cmd"}:
        return [found, *arguments]
    # Only Windows resolves az, through PATHEXT, to a batch launcher. A batch file runs through
    # cmd.exe, which re-parses the arguments and splits them at an unquoted "&". The launcher only
    # runs `..\python.exe -IBm azure.cli`, so running that Python directly keeps every argument
    # intact. `-X utf8` makes it write UTF-8, not the Windows code page, since -I ignores
    # PYTHONUTF8.
    python = launcher.parent.parent / "python.exe"
    if not python.is_file():
        raise failed(
            f"The Azure CLI's Python wasn't found for {launcher}: {python}. Install the Azure CLI "
            "from its MSI, winget or ZIP package, then run the command again; a pip, pipx or "
            "uv tool install isn't supported."
        )
    return [str(python), "-X", "utf8", "-IBm", "azure.cli", *arguments]


def _command(name: str, *arguments: str) -> list[str]:
    """The argument list that starts the tool with these arguments, without a shell."""
    return _az_command(*arguments) if name == "az" else [executable(name), *arguments]


def environment() -> dict[str, str]:
    """The environment a tool runs in: this process's, with UTF-8 Python and the Git entries added.

    `VIRTUAL_ENV` is dropped because dp-instance's own virtual environment isn't the tool's. The
    Git entries are numbered after any `GIT_CONFIG_COUNT` already holds, so they add to them.
    """
    values = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    values["PYTHONUTF8"] = "1"
    if _git_configuration:
        held = values.get("GIT_CONFIG_COUNT", "")
        count = int(held) if held.isdigit() else 0
        for index, (key, value) in enumerate(_git_configuration, start=count):
            values[f"GIT_CONFIG_KEY_{index}"] = key
            values[f"GIT_CONFIG_VALUE_{index}"] = value
        values["GIT_CONFIG_COUNT"] = str(count + len(_git_configuration))
    return values


def output(
    name: str, *arguments: str, cwd: Path | None = None, input: bytes | None = None
) -> bytes | None:
    """Run one tool to completion and return its stdout as exact bytes, or None if it fails."""
    argv = _command(name, *arguments)
    try:
        process = subprocess.run(
            argv,
            cwd=cwd,
            input=input,
            capture_output=True,
            env=environment(),
            stdin=None if input is not None else subprocess.DEVNULL,
        )
    except OSError as error:
        raise failed(f"{name} could not start: {not_started(error, argv[0])}.") from None
    return process.stdout if process.returncode == 0 else None


def timed_out(name: str, *arguments: str, timeout: float) -> Stop:
    """The stop of a tool that ran longer than ``timeout`` seconds. The Azure CLI does so on a
    busy computer."""
    said = f"{' '.join((name, *arguments[:2]))} didn't finish within {timeout:g} seconds."
    if name == "az":
        said += " Close what keeps this computer busy, then run the command again."
    return failed(said)


def run(
    name: str,
    *arguments: str,
    cwd: Path | None = None,
    input: str | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> Completed:
    """Run one tool to completion and return its output, stopping the command on a failure
    when ``check`` is set."""
    argv = _command(name, *arguments)
    try:
        process = subprocess.run(
            argv,
            cwd=cwd,
            input=input,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment(),
            stdin=None if input is not None else subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        assert timeout is not None
        raise timed_out(name, *arguments, timeout=timeout) from None
    except OSError as error:
        raise failed(f"{name} could not start: {not_started(error, argv[0])}.") from None
    completed = Completed(process.returncode, process.stdout, process.stderr)
    if check and not completed.ok:
        words = " ".join((name, *arguments[:2]))
        raise failed(f"{words} failed: {completed.first_error_line()}")
    return completed
