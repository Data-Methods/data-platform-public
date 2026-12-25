"""dp-instance's own folders for each Component Repository: your checkout is only an input.

    .dp-instance/prepare/<n>/<hash>/  what `prepare` builds: its branch in each repository it
                                    changes, `main` in the others, in a set of copies one
                                    prepare holds at a time under the set's `lock`
    .dp-instance/plan/<n>/<hash>/   what `plan` plans: `main`, a branch, or what `plan --to` and
                                    `plan --source` build, which nothing pushes, in sets of
                                    copies as `prepare`'s are; and `main` as `preflight` checks
                                    it, beside the template source `preflight --to` runs from,
                                    under another hash, until every preflight passes
    .dp-instance/secret/<n>/<hash>/ `origin/main`, which the `secret` commands run from, in sets of
                                    copies as `prepare`'s are, so one run beside an apply never
                                    changes what the apply runs
    .dp-instance/apply/<hash>/      `origin/main`, which `apply` runs and `component init` reads
    .dp-instance/src/<hash>/        the repository's template source at a target, in a folder
                                    of the run's own, which `prepare` and `plan` fetch and
                                    remove as they end

Except the template sources, each is a clone of the checkout with its objects hard-linked. It
takes the checkout's origin URL and carried Git configuration (`CARRIED`) again each time it is
used. Each keeps its environment between commands and is brought to its commit with Git alone, so
what a step leaves untracked goes, while what Git ignores, such as the environment, Terraform's
providers and the engine's machine-local files, stays. A prepare, a plan, a preflight or a secret
command takes the first set of its kind no other command holds, and a new set only when every set is
held, so they run apart without building their environments again. Commands share the copies in
`apply/` under a `lock` of its own, held only while Git works in them.
"""

from __future__ import annotations

import itertools
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from . import clock, gitops, transient
from .instance import Instance, Mapped, SourceRecord
from .outcome import failed
from .record import remove

PREPARE = "prepare"
PLAN = "plan"
SECRET = "secret"
APPLY = "apply"
SOURCE = "src"
OWN = (PREPARE, PLAN, SECRET, APPLY, SOURCE)
# The folder dp-instance 12 kept copies in for `preflight` alone, which nothing uses.
RETIRED = "preflight"
# The kinds kept in sets, each one command's at a time.
IN_SETS = (PREPARE, PLAN, SECRET)
# The kinds whose folders, but for the sets of copies, are each a run's own, which `tidy` removes by
# age alone.
RUNS_OWN = (*IN_SETS, SOURCE)
# The kinds whose one set of copies commands share.
SHARED = (APPLY,)
# A run removes its template sources as it ends; what a stopped process left goes once older than
# any prepare or plan runs, so a running one's is never removed.
RUN_OWN_SECONDS = 24 * 3600
# The file in each set of copies whose lock the command that works in the set holds.
LOCK = "lock"
# What the system answers for a file whose lock another process holds.
HELD = PermissionError if sys.platform == "win32" else BlockingIOError
# How long a wait for another command's Git lasts before it looks again, in seconds.
WAIT_SECONDS = 0.5
# The checkout's Git configuration a copy carries: identity, sign-in, GitHub access, signing,
# includes and Windows long paths.
CARRIED = (
    r"^(user\.|credential\.|gpg\.|http\.|include\.|includeif\.|commit\.gpgsign$|tag\.gpgsign$"
    r"|core\.longpaths$|core\.sshcommand$)"
)


def clone(instance: Instance, kind: str, mapped: Mapped, run: str | None = None) -> Path:
    """The repository's copy of this kind, or of one run's own, cloned from its checkout the
    first time, with the checkout's origin URL and carried configuration. What a Git command
    that was stopped left in it, a lock or a clone without its origin, never blocks a later use."""
    name = mapped.template or mapped.name
    folder = instance.own(kind, f"{run}/{name}" if run else name)
    clear_locks(folder)
    if not gitops.is_checkout_root(folder) or gitops.origin(folder) is None:
        gitops.remove(folder)
        folder.parent.mkdir(parents=True, exist_ok=True)
        gitops.git("clone", "--quiet", "--no-checkout", str(mapped.path), str(folder))
    gitops.git(
        "remote", "set-url", "origin", gitops.origin(mapped.path) or mapped.remote, cwd=folder
    )
    carry(mapped.path, folder)
    return folder


def clear_locks(folder: Path) -> None:
    """Remove each lock file a stopped Git command left in one of dp-instance's own copies, which
    Git never clears and which refuses every later command. The command holds the lock of the set
    the copy is in, so no other command's Git is running there. The rest of the copy stays, since
    a step of another command can be running from it."""
    git = folder / ".git"
    for lock in (*git.glob("*.lock"), *(git / "refs").rglob("*.lock")):
        remove(lock)


def carry(checkout: Path, folder: Path) -> None:
    """Give the copy the checkout's own carried configuration, in place of what it had."""
    for key, _ in configured(folder):
        gitops.git("config", "--local", "--unset-all", key, cwd=folder, check=False)
    for key, value in configured(checkout):
        gitops.git("config", "--local", "--add", key, value, cwd=folder)


def configured(path: Path) -> list[tuple[str, str]]:
    """Each carried configuration entry the repository sets itself, in order."""
    found = gitops.git(
        "config", "--local", "--null", "--get-regexp", CARRIED, cwd=path, check=False
    )
    entries = []
    for item in found.stdout.split("\0") if found.ok else []:
        if item:
            key, _, value = item.partition("\n")
            entries.append((key, value if "\n" in item else "true"))
    return entries


def has(folder: Path, commit: str) -> bool:
    return gitops.git("cat-file", "-e", f"{commit}^{{commit}}", cwd=folder, check=False).ok


def checkout(folder: Path, commit: str, branch: str = "main") -> Path:
    """The copy at ``commit`` on ``branch``, with anything a step left untracked removed.

    It fetches the commit from its origin when the copy lacks it, and stops when the origin does
    too. It checks out a branch because the engine's checks need one.
    """
    if not has(folder, commit):
        # A failure that doesn't look temporary means the origin hasn't the commit.
        gitops.remote_git(
            "fetch",
            "--quiet",
            "origin",
            commit,
            cwd=folder,
            answer=lambda found: transient.classify(found.stderr) is None,
        )
    if not has(folder, commit):
        raise failed(
            f"{gitops.origin(folder) or folder} has no commit {commit}; nothing has changed."
        )
    gitops.git(
        "-c",
        "advice.detachedHead=false",
        "checkout",
        "--quiet",
        "--force",
        "-B",
        branch,
        commit,
        cwd=folder,
    )
    gitops.git("clean", "--quiet", "-fd", cwd=folder)
    return folder


# GitHub's answer, over HTTPS and SSH alike, to a fetch of a repository it doesn't have.
NOT_FOUND = "repository not found"


def main_of(instance: Instance, mapped: Mapped, kind: str = APPLY, run: str | None = None) -> str:
    """The commit `main` holds on GitHub, fetched into the repository's copy of this kind.

    A repository whose origin has no `main` yet, such as one that joins before its first push,
    gives its checkout's own `main`, which that push sends. A repository GitHub says it doesn't
    have, whose checkout never had an `origin/main`, counts as one with no `main` yet: its copy
    drops every branch of its origin and points `origin` at the URL the map holds. Any other
    failed fetch stops.
    """
    folder = clone(instance, kind, mapped, run)
    found = gitops.remote_git(
        "fetch",
        "--quiet",
        "--prune",
        "origin",
        cwd=folder,
        answer=lambda found: NOT_FOUND in found.stderr.lower() and not fetched_before(mapped.path),
    )
    if not found.ok:
        gitops.git("remote", "set-url", "origin", mapped.remote, cwd=folder)
        held = gitops.git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/", cwd=folder)
        for ref in held.stdout.split():
            gitops.git("update-ref", "-d", ref, cwd=folder)
    main = gitops.git(
        "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", cwd=folder, check=False
    )
    if main.ok:
        return main.stdout.strip()
    local = gitops.git(
        "rev-parse", "--verify", "--quiet", "refs/heads/main", cwd=mapped.path, check=False
    )
    if not local.ok:
        raise failed(
            f"{mapped.stored} has no main, on GitHub or in its checkout. Commit the component's "
            "configuration on main in its checkout, then run the command again. Nothing has changed."
        )
    gitops.git("fetch", "--quiet", str(mapped.path), "main", cwd=folder)
    return local.stdout.strip()


def fetched_before(checkout: Path) -> bool:
    """Whether the checkout or copy has its origin's `main`, as it has once it was ever fetched."""
    found = gitops.git(
        "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", cwd=checkout, check=False
    )
    return found.ok


def at(instance: Instance, kind: str, mapped: Mapped, commit: str, run: str | None = None) -> Path:
    """The repository's copy of this kind at ``commit``, on `main`."""
    return checkout(clone(instance, kind, mapped, run), commit)


def mains(
    instance: Instance, kind: str = APPLY, run: str | None = None
) -> tuple[dict[str, str], dict[str, Path]]:
    """Each mapped Component Repository's `main` on GitHub, and its copy of this kind at it, or
    a run's own copy, as a command that takes no run lock reads `main` beside another."""
    components = instance.components
    commits = {key: main_of(instance, mapped, kind, run) for key, mapped in components.items()}
    copies = {
        key: at(instance, kind, components[key], commit, run) for key, commit in commits.items()
    }
    return commits, copies


@contextmanager
def git_works(instance: Instance, kind: str) -> Iterator[None]:
    """Hold the lock of the copies of this kind while Git works in them, waiting while another
    command's does. Copies a command shares with none need no lock."""
    if kind not in SHARED:
        yield
        return
    folder = instance.state / kind
    folder.mkdir(parents=True, exist_ok=True)
    said = False
    while True:
        with held(folder / LOCK) as taken:
            if taken:
                yield
                return
        if not said:
            said = True
            transient.say(f"Waiting for another dp-instance command's Git to finish in {folder}.")
        clock.sleep(WAIT_SECONDS)


@contextmanager
def own_set(instance: Instance, kind: str) -> Iterator[str]:
    """The first set of copies of this kind no other command holds, as `<kind>/<n>`, held until
    the block ends; a new set only when every set is held."""
    for number in itertools.count(1):
        folder = instance.state / kind / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        lock = folder / LOCK
        with held(lock) as taken:
            if taken:
                # When it was last taken, which `tidy` measures a set's idleness from.
                os.utime(lock, (clock.now(), clock.now()))
                yield f"{kind}/{number}"
                return


@contextmanager
def held(path: Path) -> Iterator[bool]:
    """Whether this process took the file's exclusive lock, which it holds until the block ends.

    The system releases the lock when the process ends, however it ends, so a crash strands
    nothing.
    """
    with path.open("a+b") as handle:
        taken = _lock(handle)
        try:
            yield taken
        finally:
            if taken:
                _unlock(handle)


def _lock(handle: BinaryIO) -> bool:
    """Whether it took the file's lock, or another process holds it; a drive without file locks
    stops."""
    handle.seek(0)
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except HELD:
        return False
    except OSError as error:
        raise failed(
            f"{Path(handle.name).parent} can't be locked: {error.strerror or error}. dp-instance "
            "locks its copies so that two commands never work in the same ones, and this drive has "
            "no file locks. Move the instance folder to a local drive; nothing has changed."
        ) from None
    return True


def _unlock(handle: BinaryIO) -> None:
    handle.seek(0)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def preflight_source(instance: Instance, kind: str, repository: str) -> Path:
    """The repository's template source at `preflight --to`'s target.

    It sits in the preflight's set of copies, ``kind``, under the hash of another name, so it is no
    deeper than the copies and is that command's alone while it holds the set.
    """
    return instance.own(kind, f"{repository}/{SOURCE}")


def records(copies: Mapping[str, Path]) -> dict[str, SourceRecord]:
    """Each copy's template source record."""
    found = {}
    for key, copy in copies.items():
        recorded = SourceRecord.read(copy)
        if recorded is None:
            raise failed(f"{key}'s main has no template source record.")
        found[key] = recorded
    return found


def source(instance: Instance, run: str, repository: str) -> Path:
    """The repository's template source at a run's target: a folder of that run's own, as deep
    as the copies, since prepare and plan take no run lock."""
    return instance.own(SOURCE, f"{run}/{repository}")


def tidy(instance: Instance) -> None:
    """Remove every folder of dp-instance's own that nothing uses: a repository's the map no
    longer holds, in a set of copies no command holds, every copy of a set but the first that no
    command has taken for a day, and what a stopped process left.

    What Windows holds open is removed next time.
    """
    copies = {instance.own(APPLY, key).name for key in instance.components}
    found: list[Path] = []
    for kind in OWN:
        folder = instance.state / kind
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            if item.name == LOCK:
                continue
            if kind in IN_SETS and (item / LOCK).is_file():
                _tidy_set(item, copies)
            elif _stale(item) if kind in RUNS_OWN else item.name not in copies:
                found.append(item)
    for item in (*found, instance.state / RETIRED):
        if item.exists():
            _remove(item)


def _tidy_set(folder: Path, copies: set[str]) -> None:
    """Remove from a set of copies, while no command holds it, each copy of a repository the map no
    longer holds, or every copy of a set but the first that no command has taken for a day.

    The set's folder and lock stay: a command opening the lock as it went would hold a lock nobody
    else could see.
    """
    lock = folder / LOCK
    with held(lock) as taken:
        if taken:
            idle = folder.name != "1" and _stale(lock)
            for item in list(folder.iterdir()):
                if item.name != LOCK and (idle or item.name not in copies):
                    _remove(item)


def _stale(path: Path) -> bool:
    """Whether a run's own folder, or a set of copies' lock, is older than any command
    that uses one runs; one already removed, as by the run that fetched it, isn't."""
    try:
        return clock.now() - path.stat().st_mtime >= RUN_OWN_SECONDS
    except FileNotFoundError:
        return False


def remove_own(folders: Iterable[Path]) -> None:
    """Remove the folders of a run's own, such as its template sources, as it ends."""
    for folder in folders:
        if folder.exists():
            _remove(folder)


def _remove(item: Path) -> None:
    try:
        if item.is_file():
            item.unlink()
        else:
            gitops.remove(item)
    except OSError:
        pass  # what Windows holds open goes next time


def ahead(instance: Instance, commits: Mapping[str, str]) -> list[str]:
    """Each mapped repository whose checkout's `main` holds the `main` GitHub holds and commits
    after it."""
    found = []
    for key, mapped in instance.components.items():
        own = gitops.git(
            "rev-parse", "--verify", "--quiet", "refs/heads/main", cwd=mapped.path, check=False
        )
        main = commits.get(key)
        if not own.ok or main is None or own.stdout.strip() == main:
            continue
        if has(mapped.path, main) and gitops.reaches(mapped.path, own.stdout.strip(), main):
            found.append(key)
    return found


def at_checkout(mapped: Mapped, copy: Path) -> str:
    """The copy at its checkout's `main`, fetched from the checkout; that commit."""
    gitops.git("fetch", "--quiet", str(mapped.path), "main", cwd=copy)
    commit = gitops.git("rev-parse", "FETCH_HEAD", cwd=copy).stdout.strip()
    checkout(copy, commit)
    return commit


def behind(instance: Instance, commits: Mapping[str, str]) -> list[str]:
    """Each mapped repository whose checkout's `main` lacks the `main` GitHub holds, which the
    copies read."""
    found = []
    for key, mapped in instance.components.items():
        own = gitops.git(
            "rev-parse", "--verify", "--quiet", "refs/heads/main", cwd=mapped.path, check=False
        )
        main = commits.get(key)
        if not own.ok or main is None or own.stdout.strip() == main:
            continue
        if not has(mapped.path, main) or not gitops.reaches(mapped.path, own.stdout.strip(), main):
            found.append(gitops.repository_name(mapped.remote))
    return found
