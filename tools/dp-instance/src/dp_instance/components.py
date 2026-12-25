"""Running a component's CLI as its own process, through the engine's common interface.

Each component runs under `uv run --locked` in its own checkout, so it keeps its own
engine version. With `--json` it writes one JSON object per line to stdout, its result last;
what it writes for a person goes to stderr and the run's log. Values a person supplies go only
to its stdin, as one JSON document, so they never reach the log.

The engine retries its own reads, and a failed result names the kind of temporary failure it
was; dp-instance reads that kind rather than the message, and doesn't run the command again.
When uv fails on a Windows file lock before the command starts, nothing ran, so even a write is
tried again. When the Azure CLI's token cache loses the signed-in account, a read runs once more
and a write waits for `az login` at once.

At the first interrupt the component ends on its own, as Terraform finishes what it started; a
second stops the component's whole process tree at once. On Linux and macOS each component starts
in a session of its own, so an interrupt reaches it only through dp-instance, which passes it on.
On Windows it stays in the console's process group and the console's Ctrl-C reaches it directly:
`uv run` there ignores Ctrl-C, leaving it to its command, but ends at a Ctrl-Break, so nothing
could be passed on through it. There each component's tree is held in a job object (`jobs`), which
the second interrupt ends.
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import clock, jobs, processes, transient
from .outcome import ERROR, EXIT_CODES, USAGE, SignIn, Stop, failed, waiting
from .record import outlast_a_hold

WINDOWS_FILE_LOCK = "os error 1224"
# The reason a retry's line gives.
FILE_IN_USE = "Windows reported a file in use before the command started (os error 1224)"
# How uv 0.13 reports its own failure: this exit code, then an error header and its causes.
UV_FAILED = 2
UV_ERROR = "error: "
UV_CAUSE = "  cause: "
UV_HINT = "hint: "
# uv's words for a program that couldn't start, with the program, and the cause Windows gives when
# it refused.
UV_NOT_STARTED = re.compile(
    r"Failed to (?:spawn:|query Python interpreter at|run) `?(?P<program>[^`]+)`?$"
)
WINDOWS_ACCESS_DENIED = f"(os error {processes.ACCESS_DENIED})"
# The Azure CLI's message when its token cache has lost the signed-in account, which several of
# its processes refreshing the cache at once can cause; and the command that renews the sign-in.
AZURE_TOKEN_CACHE = "does not exist in msal token cache"
AZ_LOGIN = "az login"
# The engine's words for an Azure command that failed because its sign-in needs renewing.
SIGN_IN = "sign-in needs renewing"
# Result reasons dp-instance acts on: wrong usage (`USAGE`), and a secret the component doesn't
# declare.
NOT_MINE = "not-mine"
# The event a component says what it waits for with, its message null once the wait is over.
PROGRESS = "progress"
# Commands that only read, so one the token cache failed is safe to run once more.
READS = (("steps",), ("outputs", "aggregate"), ("repo", "adoption"), ("preflight",), ("plan",))
# Checked before each call while the command holds the run lock.
_guard: Callable[[], None] | None = None
# Running component processes, and whether an interrupt is stopping them, so none starts afterwards. The lock is re-entrant because an
# interrupt's handler takes it on the main thread, which may hold it already.
_live: set[subprocess.Popen[str]] = set()
# On Windows, each running component process's job object, which holds its whole tree.
_jobs: dict[subprocess.Popen[str], int] = {}
_live_lock = threading.RLock()
_stopping = False
# What the screen says once an interrupt is passed on.
STOPPING = "Stopping: the running steps finish what they started. Ctrl-C again to stop now."
# How long a wait for a component lasts before it looks again, in seconds: on Windows a wait
# with no timeout can't be interrupted.
WAKE_SECONDS = 0.2


def _interrupt(process: subprocess.Popen[str]) -> None:
    """Pass an interrupt on to a component's process: SIGINT to `uv run`, which passes it on to
    its command. Sent to the whole session, it would reach the command twice. On Windows the
    console's Ctrl-C reaches the component itself.
    """
    if sys.platform != "win32":
        with suppress(OSError):
            process.send_signal(signal.SIGINT)


def _descendants(pid: int) -> list[int]:
    """Every process under ``pid``, as `ps` lists them; none when it can't.

    A tool the component starts in a process group of its own, such as Terraform, is in it.
    """
    try:
        listed = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    children: dict[int, list[int]] = {}
    for line in listed.splitlines():
        found = line.split()
        if len(found) == 2 and all(part.isdigit() for part in found):
            children.setdefault(int(found[1]), []).append(int(found[0]))
    tree, under = [], [pid]
    while under:
        for child in children.get(under.pop(), []):
            tree.append(child)
            under.append(child)
    return tree


def _kill(process: subprocess.Popen[str]) -> None:
    """Stop a component's whole process tree at once."""
    if sys.platform == "win32":
        job = _jobs.get(process)
        if job is not None:
            jobs.end(job)
        else:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        return
    # Each is read before any is stopped, since a process whose parent is stopped is no longer
    # under it. One that has ended already is passed over.
    under = _descendants(process.pid)
    with suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)
    for pid in under:
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _ended(processes: Iterable[subprocess.Popen[str]]) -> None:
    """Wait for each process to end, in short turns, so a second interrupt is taken at once."""
    for process in processes:
        while True:
            try:
                process.wait(timeout=WAKE_SECONDS)
                break
            except subprocess.TimeoutExpired:
                continue


def interrupted() -> None:
    """Take an interrupt (Ctrl-C, or a SIGTERM): pass the first on to every component process,
    say so once, and wait for each to end on its own, with no time limit, as Terraform finishes
    what it started. A second, arriving while they end, stops each one's whole tree at once.

    It runs in the interrupt's handler, which raises KeyboardInterrupt once it returns.
    """
    global _stopping
    with _live_lock:
        again, _stopping = _stopping, True
        live = list(_live)
    if again:
        for process in live:
            _kill(process)
        _ended(live)
        return
    if not live:
        return
    for process in live:
        _interrupt(process)
    transient.say(STOPPING)
    _ended(live)


def stopping() -> bool:
    """Whether an interrupt is stopping the command."""
    return _stopping


def no_interrupt() -> None:
    """Clear an earlier interrupt, so the next command's processes start."""
    global _stopping
    with _live_lock:
        _stopping = False


def each[T, R](work: Callable[[T], R], items: Sequence[T], at_once: int | None = None) -> list[R]:
    """``work`` on every item, ``at_once`` at a time or all at once, each result in the items'
    order. It waits in short turns, so an interrupt is taken at once."""
    with ThreadPoolExecutor(max_workers=at_once or max(len(items), 1)) as pool:
        futures = [pool.submit(work, item) for item in items]
        for _ in as_finished(futures):
            pass
        return [future.result() for future in futures]


def as_finished[T](futures: Iterable[Future[T]]) -> Iterator[Future[T]]:
    """Each of ``futures`` as it finishes, waiting in short turns, so an interrupt is taken at
    once."""
    pending = set(futures)
    while pending:
        done, pending = wait(pending, timeout=WAKE_SECONDS, return_when=FIRST_COMPLETED)
        yield from done


@contextmanager
def guarded(check: Callable[[], None]) -> Iterator[None]:
    """Have every component call run ``check`` first, which stops the command by raising."""
    global _guard
    _guard = check
    try:
        yield
    finally:
        _guard = None


def read_command(arguments: Sequence[str]) -> tuple[str, ...] | None:
    """The read-only command ``arguments`` run, if they run one."""
    return next((words for words in READS if tuple(arguments[: len(words)]) == words), None)


def signed_out(call: Call) -> bool:
    """Whether the command failed because the Azure CLI's token cache lost the signed-in
    account."""
    said = "\n".join((*call.stderr, str((call.result or {}).get("message") or ""))).lower()
    return call.status in ("failed", ERROR) and AZURE_TOKEN_CACHE in said


# Runs the console script ``sys.argv[1]`` names, as its launcher would, in the environment's own
# python: Windows Attack Surface Reduction can block the launchers uv writes, and every release's
# components have their entry points, `__main__` or not. Where two distributions name the same
# script it takes the first in the order the environment lists its distributions, as no launcher
# refuses; where none does, its last line says so.
LOADER = (
    "import sys; from importlib.metadata import entry_points; "
    "found = list(entry_points(group='console_scripts', name=sys.argv[1])); "
    'found or sys.exit(sys.argv[1] + " isn\'t installed in this environment."); '
    "sys.argv = sys.argv[1:]; sys.exit(found[0].load()())"
)


def loaded(command: str) -> list[str]:
    """How a component's command starts in its environment: its entry point, loaded by name.

    `-P` keeps the working directory, the checkout, off the import path, as a launcher does.
    """
    return ["python", "-P", "-c", LOADER, command]


def uv_run(command: str, project: Path | None) -> list[str]:
    """The launcher: `uv run --locked`, from the checkout's own project or from the target's
    fetched template source."""
    launcher = [processes.executable("uv"), "run", "--locked"]
    if project is not None:
        launcher += ["--project", str(project)]
    return [*launcher, *loaded(command)]


def uv_error(stderr: list[str]) -> list[str] | None:
    """uv's own error, when the output ends with one: its header and each cause, followed only
    by uv's hints."""
    lines = [line for line in stderr if line.strip()]
    headers = [index for index, line in enumerate(lines) if line.startswith(UV_ERROR)]
    if not headers:
        return None
    chain = [lines[headers[-1]]]
    rest = lines[headers[-1] + 1 :]
    while rest and rest[0].startswith(UV_CAUSE):
        chain.append(rest.pop(0))
    return chain if all(line.startswith(UV_HINT) for line in rest) else None


def refused_by_windows(chain: list[str]) -> str | None:
    """The program uv's own error says Windows refused to start, if it says so. An access-denied
    file isn't one, nor is another platform's error 5."""
    if sys.platform != "win32" or len(chain) < 2 or WINDOWS_ACCESS_DENIED not in chain[-1]:
        return None
    found = UV_NOT_STARTED.search(chain[-2])
    return found["program"] if found else None


def file_in_use_before_start(code: int, stderr: list[str]) -> bool:
    """Whether uv failed on a Windows file lock (os error 1224) before its command started.

    A command that started and then failed in a uv it ran itself ends with its own words or exit
    code, so it isn't mistaken for this.
    """
    chain = uv_error(stderr)
    return (
        code == UV_FAILED and chain is not None and any(WINDOWS_FILE_LOCK in line for line in chain)
    )


def uv_sync(project: Path) -> list[str]:
    """The command that builds the project's environment from its lock as `uv run --locked` does.

    It removes nothing else the environment holds.
    """
    return [processes.executable("uv"), "sync", "--locked", "--inexact", "--project", str(project)]


def built(clis: Sequence[Cli]) -> None:
    """Build once each environment that more than one of ``clis`` runs in, before they run.

    This keeps two processes from building one new environment at the same time. Separate
    environments build in parallel.
    """
    counted = Counter(cli.environment for cli in clis)
    shared = {cli.environment: cli for cli in clis if counted[cli.environment] > 1}
    if not shared:
        return
    calls = each(Cli.sync, list(shared.values()))
    for environment, call in zip(shared, calls, strict=True):
        if call.status != "done":
            raise failed(f"The environment in {environment} couldn't be built: {call.message}")


class Log:
    """A run's full log: every command, and every line it wrote. Never what it was given.

    A line that can't be written, as on a full disk, is left out, and the run goes on: a reader
    that stopped at one would leave its component waiting to write its next line for good.
    """

    def __init__(self, path: Path | None):
        self.path = path
        # Re-entrant, since an interrupt's handler writes a line on the main thread, which may be
        # writing one already.
        self._lock = threading.RLock()
        self._refused = False

    def write(self, line: str) -> None:
        path = self.path
        if path is None:
            return

        def append() -> None:
            with self._lock, path.open("a", encoding="utf-8") as stream:
                stream.write(line.rstrip("\n") + "\n")

        try:
            if self._refused:
                # Waited for once already, so the lines after it don't wait again.
                append()
            else:
                outlast_a_hold(append)
        except OSError as error:
            with self._lock:
                first, self._refused = not self._refused, True
            if first:
                transient.show(
                    f"{path} can't be written: {error.strerror or error}. The run goes on; its log "
                    "lacks what couldn't be written."
                )

    def command(self, cwd: Path, argv: list[str]) -> None:
        self.write(f"== {datetime.now().isoformat(timespec='seconds')} {cwd}$ {' '.join(argv)}")


class _Document:
    """A JSON document a process prints over many lines, held until it closes."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, line: str) -> str | None:
        """Hold a line; the whole document in one line once this line closes it."""
        self.lines.append(line)
        if line.rstrip("\r\n") not in ("}", "]"):
            return None
        try:
            return json.dumps(json.loads("".join(self.lines)))
        except ValueError:
            return None


@dataclass
class Call:
    """One component process: its result, the events it wrote and its human lines.

    Its status is its result's own, whatever its exit code; a sign-in to renew is an `error`
    that carries `waiting`. A command that wrote no result, such as `steps --json`,
    is `done` at exit code 0, and otherwise `failed`. `temporary` is the kind of temporary failure
    a failed result names, after the engine's own retries.
    """

    status: str
    code: int
    result: dict | None
    events: list[dict] = field(default_factory=list)
    stderr: list[str] = field(default_factory=list)
    stdout: str = ""
    seconds: float = 0.0
    temporary: str | None = None
    waiting: dict = field(default_factory=dict)

    def finished(self, step: str | None = None) -> list[dict]:
        return [
            event
            for event in self.events
            if event.get("event") == "step"
            and event.get("state") == "finished"
            and (step is None or event.get("step") == step)
        ]

    @property
    def sign_in(self) -> SignIn | None:
        """The sign-in to renew it ended on: an `error` or a wait that carries `waiting`. A
        `changes` result that carries `waiting` is work still running, not a sign-in."""
        if self.waiting and self.status in (ERROR, "waiting"):
            return SignIn(self.waiting.get("command"))
        return None

    def excerpt(self, lines: int = 15) -> list[str]:
        return [line for line in self.stderr if line.strip()][-lines:]

    @property
    def message(self) -> str:
        """What it said, adding that it looked temporary when it did and doesn't say so.

        Where uv itself failed, this is uv's error header and last cause, without its hints.
        """
        chain = uv_error(self.stderr)
        if self.result and self.result.get("message"):
            text = str(self.result["message"])
        elif chain is not None:
            text = chain[0].removeprefix(UV_ERROR)
            if len(chain) > 1:
                text += f": {chain[-1].removeprefix(UV_CAUSE)}"
            program = refused_by_windows(chain)
            if program is not None:
                text += f". {processes.blocked(program)}"
        else:
            last = self.excerpt(1)
            text = last[0] if last else f"exit code {self.code}"
        if self.temporary is None or "looked temporary" in text:
            return text
        end = "" if text.endswith(".") else "."
        return f"{text}{end} It looked temporary ({self.temporary}); nothing changed."

    @property
    def reason(self) -> str | None:
        """Why its result says it ended in error, where dp-instance acts on it."""
        return (self.result or {}).get("reason")


def usage(call: Call) -> bool:
    """Whether a command ended in wrong usage, as one a component doesn't have does."""
    return call.status == USAGE or (call.status == ERROR and call.reason == USAGE)


# The commands that take the instance's enabled components as the ones present.
PRESENT = frozenset({"steps", "plan", "apply", "migrate"})


@dataclass(frozen=True)
class Cli:
    """A component's CLI in its checkout; ``project`` runs another source's CLI against it."""

    command: str
    checkout: Path
    log: Log
    project: Path | None = None
    # The components the instance lists enabled, which `steps`, `plan`, `apply` and `migrate`
    # take as the ones present.
    components: frozenset[str] | None = None

    @property
    def environment(self) -> Path:
        """The project whose environment the CLI runs in."""
        return self.project if self.project is not None else self.checkout

    def argv(self, *arguments: str) -> list[str]:
        repository = ["--repo", str(self.checkout)] if self.project is not None else []
        present = (
            ["--components", ",".join(sorted(self.components))]
            if self.components is not None and arguments[:1] and arguments[0] in PRESENT
            else []
        )
        return [*uv_run(self.command, self.project), *repository, *arguments, *present]

    def _once(
        self,
        argv: list[str],
        stdin: dict | None,
        on_event: Callable[[dict], None] | None,
        on_line: Callable[[str], None] | None,
    ) -> tuple[Call, bool]:
        if _guard is not None:
            _guard()
        with _live_lock:
            if _stopping:
                # An interrupt is stopping the command: nothing more starts.
                raise KeyboardInterrupt
        self.log.command(self.checkout, argv)
        # Through the clock, so a test's step times are its own.
        started = clock.monotonic()
        try:
            process = subprocess.Popen(
                argv,
                cwd=self.checkout,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=processes.environment(),
                # Only on Linux and macOS; Windows ignores it.
                start_new_session=True,
            )
        except OSError as error:
            why = processes.not_started(error, argv[0])
            raise failed(f"{self.command} could not start: {why}.") from None
        with _live_lock:
            if sys.platform == "win32":
                # Before `uv run` starts its command, which joins the job with it.
                job = jobs.contain(process.pid)
                if job is not None:
                    _jobs[process] = job
            _live.add(process)
            if _stopping:
                # The interrupt came as it started, after its handler passed it on to the rest.
                _interrupt(process)
        try:
            return self._read(process, started, stdin, on_event, on_line)
        except BaseException:
            # Whatever cut the reading short, such as a full disk, the component finishes what it
            # started before the command ends and lets go of the run lock.
            _interrupt(process)
            _ended([process])
            raise
        finally:
            with _live_lock:
                _live.discard(process)
                if sys.platform == "win32":
                    job = _jobs.pop(process, None)
                    if job is not None:
                        jobs.close(job)

    def _read(
        self,
        process: subprocess.Popen[str],
        started: float,
        stdin: dict | None,
        on_event: Callable[[dict], None] | None,
        on_line: Callable[[str], None] | None,
    ) -> tuple[Call, bool]:
        """What a started process writes, until it ends.

        Its output is read on threads of their own while this thread waits in short turns, so an
        interrupt is taken at once and the output is still read while the process ends.
        """
        human: list[str] = []
        # `_once` opens stdout and stderr as pipes, and stdin too when there is ``stdin``.
        stdout, stderr = process.stdout, process.stderr
        assert stdout is not None and stderr is not None
        written: queue.Queue[str | None] = queue.Queue()

        def read_stderr() -> None:
            for line in stderr:
                text = line.rstrip("\n")
                human.append(text)
                self.log.write(f"   {text}")
                if on_line is not None and text.strip():
                    on_line(text.strip())

        def read_stdout() -> None:
            for line in stdout:
                written.put(line)
            written.put(None)

        reader = threading.Thread(target=read_stderr, daemon=True)
        reader.start()
        threading.Thread(target=read_stdout, daemon=True).start()
        if stdin is not None:
            assert process.stdin is not None
            try:
                process.stdin.write(json.dumps(stdin))
                process.stdin.close()
            except OSError:
                pass
        events: list[dict] = []
        result: dict | None = None
        emitted = False
        raw: list[str] = []

        def take(text: str) -> None:
            """Log a line the process printed, and read it as an event when it is one."""
            nonlocal result, emitted
            self.log.write(f" > {text}")
            try:
                event = json.loads(text)
            except ValueError:
                return
            if not isinstance(event, dict):
                return
            emitted = True
            if event.get("event") == "result":
                result = event
            else:
                events.append(event)
                if on_event is not None:
                    on_event(event)

        # A document printed over many lines, such as `steps --json`'s, is held until it closes
        # and logged as one line; lines held that never close into one are read as they came.
        document: _Document | None = None
        while True:
            try:
                line = written.get(timeout=WAKE_SECONDS)
            except queue.Empty:
                continue
            if line is None:
                break
            raw.append(line)
            text = line.strip()
            if not text:
                continue
            if document is None and not emitted and text in ("{", "["):
                document = _Document()
            if document is None:
                take(text)
                continue
            closed = document.add(line)
            if closed is not None:
                self.log.write(f" > {closed}")
                document = None
        for held in document.lines if document is not None else []:
            if held.strip():
                take(held.strip())
        _ended([process])
        code = process.returncode
        while reader.is_alive():
            reader.join(WAKE_SECONDS)
        if result is not None and result.get("status") in EXIT_CODES:
            status = result["status"]
        else:
            status = "done" if code == 0 else "failed"
        call = Call(status, code, result, events, human, "".join(raw), clock.monotonic() - started)
        call.waiting = (result or {}).get("waiting") or {}
        return call, not emitted and file_in_use_before_start(code, human)

    def label(self, arguments: Sequence[str]) -> str:
        """The command, as a retry's line names it: its CLI and its words."""
        return " ".join((self.command, *(read_command(arguments) or arguments[:1])))

    def _report(self, line: str) -> None:
        """Log a retry's line beside the command it retries, and show it."""
        self.log.write(f"   {line}")
        transient.show(line)

    def _started(
        self,
        label: str,
        argv: list[str],
        stdin: dict | None = None,
        on_event: Callable[[dict], None] | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> Call:
        """One process, tried again after each of `transient`'s waits while uv fails on a
        Windows file lock before the command starts; the last failure stands."""
        retried = 0
        while True:
            call, locked = self._once(argv, stdin, on_event, on_line)
            if not locked or not transient.retries(
                FILE_IN_USE, retried, label=label, report=self._report
            ):
                return call
            retried += 1

    def sync(self) -> Call:
        """Build the CLI's environment from its lock, as its first `uv run` would."""
        return self._started(f"uv sync {self.environment.name}", uv_sync(self.environment))

    def run(
        self,
        *arguments: str,
        stdin: dict | None = None,
        on_event: Callable[[dict], None] | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> Call:
        """Run one command.

        uv failing on a Windows file lock before the command starts, usually an antivirus scan
        of uv's cache, is retried. A read that the Azure CLI's token cache failed runs once more,
        since several of its processes refreshing the cache at once can break it for a moment;
        if it fails again it waits for `az login`. A write waits for `az login` at once.
        """
        call = self._started(self.label(arguments), self.argv(*arguments), stdin, on_event, on_line)
        reads = read_command(arguments) is not None
        if signed_out(call) and reads:
            self._report(
                f"{self.label(arguments)}: the Azure CLI's token cache lost the signed-in account; "
                "running it once more."
            )
            call = self._started(
                self.label(arguments), self.argv(*arguments), stdin, on_event, on_line
            )
        if signed_out(call):
            # An error stays an error and any other status waits; either way `waiting` names the
            # sign-in command.
            call.status = ERROR if call.status == ERROR else "waiting"
            call.waiting = {"command": AZ_LOGIN}
        if call.status in ("failed", ERROR):
            call.temporary = (call.result or {}).get("temporary") or None
        return call

    def document(self, *arguments: str) -> dict:
        """The one JSON document a command prints, such as `steps --json`.

        A command that waits stops, naming the command a person runs first.
        """
        return self.parsed(self.run(*arguments), *arguments)

    def parsed(self, call: Call, *arguments: str) -> dict:
        """The one JSON document a call of ``arguments`` printed; one that failed or waits stops."""
        if call.status != "done":
            message = f"{self.command} {' '.join(arguments)} failed: {call.message}"
            if call.status == "waiting" or call.waiting.get("command"):
                raise waiting(message, command=call.waiting.get("command"))
            if call.temporary is not None:
                raise Stop("failed", message, reason="transient")
            raise failed(message)
        try:
            found = json.loads(call.stdout)
        except ValueError:
            raise failed(
                f"{self.command} {' '.join(arguments)} printed no JSON document."
            ) from None
        if not isinstance(found, dict):
            raise failed(f"{self.command} {' '.join(arguments)} printed no JSON object.")
        return found
