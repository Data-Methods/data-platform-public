"""What every command shares: options, screen, instance, releases, shared state and run lock.

`apply` and the commands that change the platform hold the run lock from start to exit; `plan`
and `prepare` hold none. The lock lives in the state account the initial deployment creates, so
until that account exists every command that takes the lock refuses. A run that stopped is never
carried on: each command is a new run.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import applied, clock, components, github, gitops, listing, lock, places, template_access
from .instance import Instance, state_folder
from .manifest import Releases
from .outcome import Stop, ended_by, failed
from .record import Record, now
from .screen import Screen
from .shared import CONTAINER, Shared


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
    approve_destroys: bool = False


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
        # The run's record, which keeps how the command stopped.
        self._kept: Record | None = None
        # Another command's lock and the command's verb, while the command decides whether to ask.
        self._beside: tuple[Stop, str] | None = None
        # The holder of the run lock this command last said it waits for, once it has said one.
        self._waited_on: tuple[lock.Holder | None] | None = None
        # The login the GitHub CLI is signed in with, by host, once asked.
        self.logins: dict[str, str] = {}

    @property
    def interactive(self) -> bool:
        return self.screen.interactive

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.instance.root).as_posix()
        except ValueError:
            return str(path)

    def viewer(self, folder: Path, url: str) -> str:
        """The login the GitHub CLI is signed in with where the repository at ``url`` is, asked
        once per host."""
        host = gitops.parse_repository_url(url)[0] or "github.com"
        if host not in self.logins:
            self.logins[host] = github.viewer(folder, host)
        return self.logins[host]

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
        self,
        command: str,
        anyway: str | None = None,
        *,
        deferred: bool = False,
        waits: bool = True,
    ) -> Iterator[None]:
        """Hold the run lock while the command runs.

        A lock another command holds is waited for at a terminal, until it is released or the
        person stops the wait with Ctrl-C, unless the command ``waits`` not; without a terminal it
        refuses. With ``anyway``, the command's verb, it is no refusal at a terminal: a person who
        says yes runs the command without it. ``deferred`` leaves that to
        the command, which calls `beside_lock` once it knows whether to ask. A stop or an
        interrupt inside it is kept in the run's record, with its result (`recorded`).
        """
        try:
            if not self._account_ready():
                raise failed(
                    f"The instance's state account doesn't exist yet, so {command} can't take the run "
                    "lock: the initial deployment creates it. Nothing has changed."
                )
            try:
                self._take_lock(command, waits=waits and anyway is None)
            except Stop as stop:
                if anyway is None or stop.detail.get("reason") != "locked":
                    raise
                if deferred:
                    self._beside = (stop, anyway)
                else:
                    self._go_on_beside(stop, anyway)
            with self.recorded():
                yield
        finally:
            self._held.close()
            if self.shared is not None:
                self.shared.lock = None
            self.lock = None

    @contextmanager
    def recorded(self) -> Iterator[None]:
        """Keep what ends the command inside it, a stop, an interrupt or a file the workstation
        refuses, in the run's record, with its result."""
        try:
            yield
        except (Stop, KeyboardInterrupt, OSError) as error:
            if self._kept is not None:
                self._kept.cut(ended_by(error))
            raise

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

    def _take_lock(self, command: str, *, waits: bool) -> None:
        """Take the run lock, waiting at a terminal while another command holds it when the
        command ``waits``."""
        shared = self.connect()
        while True:
            held = lock.RunLock(shared, lock.Holder(command, None, *self._holder(), now()))
            self._held.callback(held.release)
            try:
                held.acquire()
                break
            except Stop as stop:
                if not waits or not self.interactive or stop.detail.get("reason") != "locked":
                    raise
                self._wait_for_lock(stop)
        self.lock = shared.lock = held
        self._held.enter_context(components.guarded(held.check))

    def _wait_for_lock(self, stop: Stop) -> None:
        """Wait a while for the run lock another command holds, saying who holds it and for how
        long; Ctrl-C stops the wait, as it stops the command."""
        holder = stop.detail.get("holder")
        found = lock.Holder(**holder) if holder is not None else None
        if (found,) != self._waited_on:
            # Each holder is named once, and the spinner counts the time it has held the lock.
            self._waited_on = (found,)
            said = found.describe() if found is not None else "just taken by a command"
            self.screen.note(
                f"Another dp-instance command holds the instance's run lock: {said}. Waiting until "
                "it is released; Ctrl-C stops waiting."
            )
        held = f", held for {lock.held_for(found)}" if found is not None else ""
        self.screen.working(f"Waiting for the run lock{held}")
        clock.sleep(lock.WAIT_SECONDS)

    def _holder(self) -> tuple[str, str]:
        return self.operator["who"], self.operator["host"]

    def name(self, run: Record) -> None:
        """Keep the run's record, which keeps how the command stopped, and name it on the run
        lock, when held."""
        self._kept = run
        if self.lock is not None:
            self.lock.name(run.id)

    def say_on_lock(self, platform: str) -> None:
        """Name on the run lock, when held, what the platform runs as the header says it."""
        if self.lock is not None:
            self.lock.say(platform)

    def own_set(self, kind: str) -> str:
        """A set of copies of this kind that no other command holds, held until the command ends."""
        return self._held.enter_context(places.own_set(self.instance, kind))

    def mains(
        self, kind: str = places.APPLY, run: str | None = None
    ) -> tuple[dict[str, str], dict[str, Path]]:
        """Each repository's `main` on GitHub and its copy (`places.mains`); the header names each
        checkout behind it, whose files a person reads."""
        with places.git_works(self.instance, kind):
            commits, copies = places.mains(self.instance, kind, run)
            for key in _kept(self.instance, commits, copies):
                commits[key] = places.at_checkout(self.instance.components[key], copies[key])
        self.screen.stale = [
            f"Your checkout of {name} is behind main; run {gitops.UPDATE_MAIN}."
            for name in places.behind(self.instance, commits)
        ]
        return commits, copies


def _kept(instance: Instance, commits: dict[str, str], copies: dict[str, Path]) -> list[str]:
    """Each repository a destroy kept that its checkout is taking up again: its checkout's `main`
    is ahead of GitHub's, as `component init` leaves it, and the Component Outputs register none
    of its components. Its `main` is the checkout's, which `first-push` fast-forwards GitHub's
    to. A deployed component's local commits reach GitHub only by its pull request, so while the
    Component Outputs can't be read, every repository reads GitHub's `main`."""
    found = places.ahead(instance, commits)
    if not found:
        return []
    outputs = applied.attempt(instance, copies)
    if outputs.found is None:
        return []
    deployed = applied.registered(outputs.found)
    return [
        key
        for key in found
        if not {item.key for item in listing.read(key, instance.components[key].path).components}
        & deployed
    ]


def who(item: dict) -> str:
    """Who ran a command and where, as a record names them."""
    return f"{item.get('who') or 'someone'} on {item.get('host') or 'another workstation'}"
