"""`dp-instance self update`: install the dp-instance a Release Manifest names.

The manifest is the one `--to` names, a published Platform Version or a manifest file; else, in
an instance folder, the published release Infrastructure's `origin/main` records, which names its
commit; else the newest published. Its `dp_instance` entry is read before anything else of it, so
a manifest this dp-instance can't read still names the one that can: a commit and version, the
oldest dp-instance that runs a published release, or a candidate's development commit. The
command starts no run, so there is nothing to resume.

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

from rich.text import Text

from . import gitops, installed, manifest, processes, targets
from .instance import INFRASTRUCTURE, Instance, SourceRecord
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


def _manifest(screen: Screen, start: Path, to: str | None) -> tuple[str, str, str]:
    """The manifest's raw JSON, its origin and its title: the one ``to`` names, the published
    release the instance's Infrastructure `main` records, or the newest published."""
    if to is not None and not targets.is_version(to):
        found = read_text(Path(to))
        return found, to, Path(to).name
    root = Instance.locate(start)
    # Outside an instance folder the releases are read into a folder of their own, then dropped.
    releases = (
        releases_of(root)
        if root is not None
        else Releases(Path(tempfile.mkdtemp(prefix="dp-instance-")) / "releases.git")
    )
    screen.begin("the Release Manifest")
    published = releases.published()
    if to is not None:
        if to not in published:
            raise failed(f"Platform {to} isn't published. Nothing installed.")
        return releases.text(to), f"platform-release/{to}", f"Platform {to}"
    if root is None:
        if not published:
            raise failed("No Platform Release is published yet. Nothing installed.")
        newest = list(published)[-1]
        return releases.text(newest), f"platform-release/{newest}", f"Platform {newest}"
    record = _main_record(root)
    version = record.platform_version if record is not None else None
    named = (
        record is not None
        and version in published
        and _names(releases.document(version), record.commit)
    )
    if version in published and not named:
        # Infrastructure's `main` carries a source on a published release.
        raise failed(
            f"This instance runs a source on Platform {version}. Run `dp-instance self update "
            f"--to {version}`, which installs the dp-instance its release names. Nothing installed."
        )
    if not named or version is None:
        raise failed(
            "This instance runs a candidate, which no published release names. Run "
            "`dp-instance self update --to <its candidate file>`. Nothing installed."
        )
    return releases.text(version), f"platform-release/{version}", f"Platform {version}"


def _names(document: dict, commit: str) -> bool:
    """Whether a published manifest names Infrastructure at ``commit``: schema 4 in its
    `templates`, schema 3 in its `sources`."""
    entry = (document.get("templates") or {}).get(INFRASTRUCTURE)
    if isinstance(entry, dict):
        return entry.get("commit") == commit
    return (document.get("sources") or {}).get(INFRASTRUCTURE) == commit


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise failed(
            f"{path} can't be read: {error.strerror or error}. Nothing installed."
        ) from None


def _installed(own: str | None, tool: manifest.Tool) -> bool:
    """Whether the dp-instance a manifest names is the one installed: the same commit, or, with no
    record of the commit installed, the same version."""
    found = installed.origin()
    if found is not None and tool.commit is not None:
        return found[1] == tool.commit
    return tool.version is not None and own == tool.version


def self_update(screen: Screen, start: Path, to: str | None) -> Result:
    own = installed.version()
    text, origin, title = _manifest(screen, start, to)
    tool = manifest.dp_instance_entry(text, origin)
    detail: dict[str, object] = {"installed": own, "manifest": origin}
    message: str | None = None
    if tool is None:
        raise failed(f"{title} names no dp-instance. Nothing installed.")
    detail["target"] = tool.version
    if tool.minimum and tool.version is not None and installed.at_least(own, tool.version):
        message = f"dp-instance {own} runs it; nothing to install."
    elif _installed(own, tool):
        message = f"dp-instance {own} is installed already; nothing to install."
    if message is not None:
        screen.end()
        screen.blank()
        screen.note(message, "bold green")
        return Result("self update", NO_CHANGES, message, detail=detail)
    wanted = tool.version or "at the commit it names"
    screen.end()
    screen.blank()
    screen.print(Text(f"Installs dp-instance {wanted}, which {title} names."))
    arguments = ["tool", "install", "--reinstall", tool.spec]
    again = f'uv tool install --reinstall "{tool.spec}"'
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
