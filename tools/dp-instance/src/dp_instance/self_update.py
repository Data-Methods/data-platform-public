"""`dp-instance self update`: install the newest published dp-instance that runs the instance's
platform, or with `--to` an exact one.

Each published version is a `dp-instance/X.Y.Z` tag of data-platform-public, which uv installs
from. In an instance folder, `self update` fetches the Infrastructure checkout's `origin/main` and
takes the Platform Version its record names, so a `main` partly merged goes by Infrastructure's.
It installs the newest published version that runs that release (`Releases.runner`), and never
one older than the installed. Outside an instance folder it installs the newest. `--to` installs
exactly the version it names and keeps nothing; the version it installs refuses, when it runs, a
release it doesn't run. The command starts no run, so there is nothing to resume.

Windows keeps a running program's files in use, so there dp-instance hands the install to uv in a
process of its own. That process waits for dp-instance and the launchers that started it to end,
and tries again while another program, such as an antivirus scan, still holds a file open. The
last line of its log says when the install has finished, and so does the window that started
dp-instance, when there is one. Elsewhere uv replaces dp-instance while it runs.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import gitops, installed, manifest, processes
from .instance import Instance, SourceRecord
from .manifest import Releases
from .outcome import NO_CHANGES, Result, failed
from .screen import Screen
from .session import releases_of

# Windows process creation flags: no console, and out of the console's Ctrl+C group.
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
# The programs that start dp-instance on Windows, whose files stay in use while it runs: uv's
# launcher and the Python of dp-instance's own tool environment.
LAUNCHER = "dp-instance.exe"
PYTHONS = ("python.exe", "pythonw.exe")
# Runs in the base Python, which the install doesn't replace: waits for each named process to
# end, then runs the command with its output in a log file and no console window of its own. An
# attempt that finds a file still in use (uv's "os error 32", "5" or "1224") is tried twice more.
# The last line says whether the install finished; it also goes to the console of the process
# that started dp-instance, while that console is still open.
WAITER = r"""
import ctypes, subprocess, sys, time
from ctypes import wintypes
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.restype = wintypes.HANDLE
kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel.AttachConsole.argtypes = (wintypes.DWORD,)
waited, log, console, installed, failed = sys.argv[1:6]
command = sys.argv[6:]
for process in filter(None, waited.split(",")):
    handle = kernel.OpenProcess(0x00100000, False, int(process))
    if handle:
        kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
        kernel.CloseHandle(handle)
IN_USE = (
    "os error 32", "os error 5", "os error 1224", "being used by another process",
    "Access is denied", "user-mapped section open",
)
PAUSES = (2, 5)
with open(log, "w", encoding="utf-8") as output:
    for attempt in range(len(PAUSES) + 1):
        found = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=0x08000000,
        )
        text = found.stdout + found.stderr
        output.write(text)
        output.flush()
        if found.returncode == 0 or attempt == len(PAUSES) or not any(item in text for item in IN_USE):
            break
        output.write("Files were still in use; trying again.\n")
        output.flush()
        time.sleep(PAUSES[attempt])
    line = installed if found.returncode == 0 else failed
    output.write(line + "\n")
if console != "0" and kernel.AttachConsole(int(console)):
    try:
        with open("CONOUT$", "w", encoding="utf-8") as screen:
            screen.write("\n" + line + "\n")
    except OSError:
        pass
"""


def published() -> list[str]:
    """Every published dp-instance version, oldest first."""
    return manifest.tool_versions(
        gitops.remote_refs(manifest.RELEASES_URL, f"{manifest.TOOL_TAG_PREFIX}*")
    )


def chain() -> tuple[list[int], int | None]:
    """On Windows, this process and the launchers that started it, innermost first, and the
    process that started them when it has a console.

    A launcher is uv's `dp-instance.exe` or the Python of dp-instance's own tool environment,
    never another program such as a Python harness running dp-instance. Each keeps its program
    file in use until it ends, a moment after the one it started. The process above them, such as
    the shell, keeps its console open after dp-instance ends. It is None when there is none, or
    when dp-instance runs with no console window, as an agent's or a service's process may.
    """
    if sys.platform != "win32":
        raise OSError("The launchers are found only on Windows.")
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.GetConsoleWindow.restype = wintypes.HWND
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    environment = Path(sys.prefix).resolve()

    def in_environment(process: int) -> bool:
        handle = kernel.OpenProcess(0x1000, False, process)
        if not handle:
            return False
        try:
            size = wintypes.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                return False
            return Path(path.value).resolve().is_relative_to(environment)
        finally:
            kernel.CloseHandle(handle)

    found = [os.getpid()]
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return found, None
    parents: dict[int, tuple[int, str]] = {}
    entry = Entry()
    entry.dwSize = ctypes.sizeof(Entry)
    try:
        listed = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while listed:
            parents[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile.casefold())
            listed = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    parent = parents.get(found[0], (0, ""))[0]
    while (
        parent
        and parent not in found
        and (
            parents.get(parent, (0, ""))[1] == LAUNCHER
            or (parents.get(parent, (0, ""))[1] in PYTHONS and in_environment(parent))
        )
    ):
        found.append(parent)
        parent = parents[parent][0]
    console = parent and parent in parents and parent not in found and kernel.GetConsoleWindow()
    return found, (parent if console else None)


def hand_off(
    command: list[str], waited: list[int], log: Path, *, console: int | None, done: str, broken: str
) -> subprocess.Popen:
    """On Windows, run ``command`` from a process of its own once every process in ``waited``
    ends, with its output in ``log``. The last line, ``done`` or ``broken``, also goes to the
    console of ``console``, the process that started dp-instance."""
    python = Path(sys.base_prefix) / "python.exe"
    return subprocess.Popen(
        [
            str(python),
            "-I",
            "-c",
            WAITER,
            ",".join(str(item) for item in waited),
            str(log),
            str(console or 0),
            done,
            broken,
            *command,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        env=processes.environment(),
    )


def windows() -> bool:
    return sys.platform == "win32"


def main_runner(releases: Releases, record: SourceRecord | None) -> tuple[str | None, str]:
    """The newest published dp-instance that runs the release Infrastructure's record on `main`
    names, and that release as a sentence names it; None when it names no published release, or
    no published dp-instance runs it."""
    version = record.platform_version if record is not None else None
    if record is not None and record.channel != "stable":
        return None, f"a candidate of Platform {version}" if version else "a candidate"
    if version is None:
        return None, "no Platform Version"
    if version not in releases.published():
        return None, f"Platform {version}"
    return releases.runner(version), f"Platform {version}"


def _main_record(root: Path) -> SourceRecord | None:
    """Infrastructure's record on its checkout's `origin/main`, fetched now."""
    infrastructure = Instance.load(root).infrastructure
    if infrastructure is None:
        raise failed(
            "This instance maps no Infrastructure checkout, whose main names its Platform "
            "Version; nothing installed. `dp-instance self update --to <version>` installs a "
            "given version."
        )
    gitops.remote_git("fetch", "--quiet", "origin", "main", cwd=infrastructure.path)
    return SourceRecord.read(infrastructure.path, "refs/remotes/origin/main")


def self_update(screen: Screen, start: Path, to: str | None) -> Result:
    own = installed.version()
    root = Instance.locate(start)
    screen.begin("the published versions")
    versions = published()
    if not versions:
        raise failed("No dp-instance version is published yet.")
    newest = versions[-1]
    if to is not None and to not in versions:
        raise failed(f"dp-instance {to} isn't published. Published: {', '.join(versions)}.")
    wanted: str | None = to or newest
    what = None
    if to is None and root is not None:
        wanted, what = main_runner(releases_of(root), _main_record(root))
    detail: dict[str, object] = {"installed": own, "newest": newest, "target": wanted}
    screen.blank()
    screen.labelled("Installed:", own or "a local copy, not a published version")
    screen.labelled("Newest Published:", newest)
    if to is not None:
        screen.labelled("Asked For:", to)
    elif what is not None and wanted is not None:
        screen.labelled(f"Runs {what}:", wanted)
    if wanted is None:
        message: str | None = (
            f"main records {what}, which no published dp-instance runs. Nothing installed. "
            "`dp-instance self update --to <version>` installs a given version."
        )
    elif to is None and what is None and installed.at_least(own, wanted):
        message = f"dp-instance {own} is the newest published version; nothing to install."
    elif to is None and own == wanted:
        message = (
            f"dp-instance {own} is installed, and nothing newer runs {what}; nothing to install."
        )
    elif to is None and installed.at_least(own, wanted):
        # The newest that runs the release is older, so this one doesn't run it.
        message = (
            f"dp-instance {own} doesn't run {what}, and self update never goes back. "
            f"`dp-instance self update --to {wanted}` installs the one that does."
        )
    elif own == wanted:
        message = f"dp-instance {own} is installed already; nothing to install."
    else:
        message = None
    if message is not None:
        screen.end()
        screen.blank()
        screen.note(message, "bold green")
        return Result("self update", NO_CHANGES, message, detail=detail)
    assert wanted is not None
    tag = manifest.tool_tag(wanted)
    arguments = ["tool", "install", "--reinstall", manifest.install_spec(tag)]
    again = manifest.install_command(tag)
    screen.begin("the install")
    if windows():
        log = Path(tempfile.gettempdir()) / "dp-instance-self-update.log"
        waited, console = chain()
        try:
            hand_off(
                [processes.executable("uv"), *arguments],
                waited,
                log,
                console=console,
                done=f"dp-instance {wanted} is installed.",
                broken=(
                    f"uv couldn't install dp-instance {wanted}, and dp-instance may not run until it does: "
                    f"its output is in {log}. Install it again in a new window: {again}"
                ),
            )
        except OSError as error:
            raise failed(
                f"The install of dp-instance {wanted} couldn't start: {error}. Nothing was installed. "
                f"Install it in a new window: `{again}`."
            ) from None
        detail.update(log=str(log), console=console is not None)
        message = (
            f"uv installs dp-instance {wanted} once this command ends, and dp-instance doesn't run "
            f"until it has. The last line of {log} says when: 'dp-instance {wanted} is installed.'"
            + (" This window says it too." if console is not None else "")
        )
    else:
        found = processes.run("uv", *arguments, check=False)
        if not found.ok:
            raise failed(
                f"uv couldn't install dp-instance {wanted}: "
                f"{found.first_error_line().rstrip('.')}. Run `{again}` again."
            )
        message = f"Installed dp-instance {wanted}."
    screen.end()
    screen.blank()
    screen.note(message, "bold green")
    return Result("self update", NO_CHANGES, message, detail=detail)
