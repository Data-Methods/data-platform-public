"""What every command shares: options, screen, instance, releases, shared state and run lock.

The commands that read or change the platform hold the run lock from start to exit. The lock
lives in the state account the initial deployment creates, so until that account exists every
command that takes the lock refuses. A run that stopped is never carried on: each command is a
new run.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import components, gitops, lock, template_access
from .instance import Instance, state_folder
from .manifest import Manifest, Releases, parse
from .outcome import Stop, failed
from .record import Record, now
from .screen import Screen
from .shared import CONTAINER, Shared

# How a stop names a Candidate Manifest taken from the open change.
CHANGE_MANIFEST = "the open change's candidate"


def terminal() -> bool:
    """Whether a person is at this command: both stdin and stdout are a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def releases_of(root: Path) -> Releases:
    """The published releases, cached in the instance folder's `.dp-instance/releases.git`."""
    return Releases(state_folder(root) / "releases.git")


@dataclass(frozen=True)
class Options:
    json: bool = False
    auto_approve: bool = False


class Session:
    def __init__(self, options: Options, start: Path, *, screen: Screen | None = None):
        self.options = options
        self.screen = screen or Screen(json_mode=options.json, interactive=terminal())
        self.instance = Instance.find(start)
        self.instance.check()
        # So the Git commands and component CLIs it starts use the instance's template access.
        gitops.pass_configuration(template_access.rewrites(self.instance.key, self.instance))
        self.releases = releases_of(self.instance.root)
        # The shared state as located from configuration, and once reached; the run lock while
        # this command holds it.
        self._located: Shared | None = None
        self.shared: Shared | None = None
        self.lock: lock.RunLock | None = None
        self._operator: dict[str, str] | None = None
        self._held = ExitStack()
        # The run record to upload as the command ends.
        self._kept: Record | None = None
        # Another command's lock and the command's verb, while the command decides whether to ask.
        self._beside: tuple[Stop, str] | None = None

    @property
    def interactive(self) -> bool:
        return self.screen.interactive

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.instance.root).as_posix()
        except ValueError:
            return str(path)

    def located(self) -> Shared:
        """The instance's shared state, located from configuration, not yet reached."""
        if self._located is None:
            self._located = Shared.of(self.instance)
        return self._located

    @property
    def operator(self) -> dict[str, str]:
        """Who runs this command, by the account the storage token's claims name, and on which
        workstation."""
        if self._operator is None:
            self._operator = lock.operator(self.located())
        return self._operator

    def connect(self) -> Shared:
        """The instance's shared state, reached once; refuse an account without its container."""
        if self.shared is None:
            found = self.located()
            if not found.ready():
                raise failed(
                    f"Container {CONTAINER} in storage account {found.location.account}, which holds "
                    "the instance's shared state, doesn't exist: the initial deployment creates it, "
                    f"or `{found.creation}` does. Nothing has changed."
                )
            self.shared = found
        return self.shared

    def _account_ready(self) -> bool:
        """Whether the state account exists, reaching the shared state in it.

        It is False only when Azure Resource Manager says there's no account yet; any other
        failure stops the command.
        """
        try:
            self.connect()
        except Stop as stop:
            if stop.detail.get("reason") != "unanswered" or self.located().account_exists():
                raise
            return False
        return True

    @contextmanager
    def locked(
        self, command: str, anyway: str | None = None, *, deferred: bool = False
    ) -> Iterator[None]:
        """Hold the run lock while the command runs.

        With ``anyway``, the command's verb, a lock another command holds is no refusal at a
        terminal: a person who says yes runs the command without it. ``deferred`` leaves that to
        the command, which calls `beside_lock` once it knows whether to ask. A stop or an
        interrupt inside it is kept in the run's record, with its result. On exit, the run's log
        and record are uploaded first, then the lock is released.
        """
        try:
            if not self._account_ready():
                raise failed(
                    f"The instance's state account doesn't exist yet, so {command} can't take the run "
                    "lock: the initial deployment creates it. Nothing has changed."
                )
            try:
                self._take_lock(command)
            except Stop as stop:
                if anyway is None or stop.detail.get("reason") != "locked":
                    raise
                if deferred:
                    self._beside = (stop, anyway)
                else:
                    self._go_on_beside(stop, anyway)
            yield
        except (Stop, KeyboardInterrupt) as ended:
            # Every command that stops inside the lock ends its run recorded here, with its result.
            kept = self._kept
            if kept is not None and kept.status == "running":
                said = (
                    ended
                    if isinstance(ended, Stop)
                    else Stop("failed", "Interrupted.", reason="interrupted")
                )
                kept.result(said.ends, said.message)
                kept.stop(said.status, said.detail.get("reason", said.status), said.message)
            raise
        finally:
            try:
                if self._kept is not None and self.shared is not None:
                    self.shared.keep(self._kept)
            finally:
                # Release the lock however the upload ends, an interrupt included.
                self._held.close()
                if self.shared is not None:
                    self.shared.lock = None
                self.lock = None

    def beside_lock(self, *, asked: bool) -> None:
        """Go on beside the lock another command holds, when `locked` left it to the command:
        asking a person at a terminal when ``asked``, else going on."""
        if self._beside is None:
            return
        stop, anyway = self._beside
        self._beside = None
        if asked:
            self._go_on_beside(stop, anyway)

    def _go_on_beside(self, stop: Stop, anyway: str) -> None:
        """Ask a person at a terminal whether to go on beside another command's lock, raising
        its refusal on a no or without a terminal."""
        if not self.interactive:
            raise stop
        asked = f"There is already a platform lock. {anyway} anyway?"
        self.screen.blank()
        if self.screen.choose([("y", anyway.split()[0].lower()), ("n", "stop")], asked) != "y":
            raise stop

    def _take_lock(self, command: str) -> None:
        shared = self.connect()
        held = lock.RunLock(shared, lock.Holder(command, None, *self._holder(), now()))
        self._held.callback(held.release)
        held.acquire()
        self.lock = shared.lock = held
        self._held.enter_context(components.guarded(held.check))

    def _holder(self) -> tuple[str, str]:
        return self.operator["who"], self.operator["host"]

    def name(self, run: Record) -> None:
        """Keep the run's record: name it on the run lock, when held, and upload it as the command
        ends.
        """
        self._kept = run
        if self.lock is not None:
            self.lock.name(run.id)

    def change(self) -> dict | None:
        """The instance's open change, as its shared state records it."""
        return self.shared.change() if self.shared is not None else None

    def candidates(self) -> list[Manifest]:
        """The Candidate Manifest the open change was prepared with, if it has one.

        It is what `main` records once the change's pull requests are merged, and it is read from
        the shared state, so any workstation has it.
        """
        change = self.change() or {}
        text = change.get("manifest")
        try:
            return [parse(text, str(change.get("candidate") or CHANGE_MANIFEST))] if text else []
        except Stop:
            return []


def who(item: dict) -> str:
    """Who ran a command and where, as a record names them."""
    return f"{item.get('who') or 'someone'} on {item.get('host') or 'another workstation'}"
