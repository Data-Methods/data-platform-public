"""Git operations on checkouts, remotes and tags.

dp-instance commits and pushes only in its own copies and merges nothing; in your checkout it
commits only what you say to. A read from a remote that fails for a moment is retried."""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import shutil
import stat
import sys
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from . import processes, transient
from .outcome import Stop, failed

COMMIT = re.compile(r"^[0-9a-f]{40}$")
# A branch's name as dp-instance takes one: never an option, and a name Git takes as a branch's,
# never one with `..`, `//`, `/.` or a `.lock` part, or that ends in `/` or `.`.
BRANCH = re.compile(r"(?!.*(?:\.\.|//|/\.|\.lock(?:/|$)|[/.]$))[A-Za-z0-9][A-Za-z0-9._/-]*")
DEVELOPMENT_SUFFIX = "-dev"
# Template access reaches GitHub's SSH on the HTTPS port, which networks that close port 22
# still allow. Its host keys are github.com's, so ssh checks the github.com entry in known_hosts.
TEMPLATE_HOST = "ssh.github.com"
TEMPLATE_PORT = 443
TEMPLATE_HOST_KEY = "github.com"
# Seconds ssh waits to connect, so a network that drops the connection fails quickly.
TEMPLATE_CONNECT_TIMEOUT = 15
# OpenSSH failing to reach that host, or something on the way, such as a proxy inspecting HTTPS,
# ending the connection before GitHub's SSH answers.
TEMPLATE_BLOCKED = re.compile(
    rf"(?:connect to host|resolve hostname) {re.escape(TEMPLATE_HOST)}"
    rf"|kex_exchange_identification|banner exchange|by \S+ port {TEMPLATE_PORT}\b",
    re.IGNORECASE,
)
# A connection to that host that was never made, which waiting doesn't fix, so it isn't retried.
UNREACHABLE = re.compile(
    rf"connect to host {re.escape(TEMPLATE_HOST)} port {TEMPLATE_PORT}: ", re.IGNORECASE
)
ALLOW = (
    f"Ask the network's administrators to allow outbound TCP port {TEMPLATE_PORT} to "
    f"{TEMPLATE_HOST}, passed as SSH without HTTPS inspection or proxying."
)
# GitHub's ED25519 host key fingerprint, as GitHub publishes it.
TEMPLATE_HOST_KEY_FINGERPRINT = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"
# What confirms GitHub's host key, once, where ssh can ask.
CONFIRM_HOST_KEY = (
    f"This workstation hasn't confirmed GitHub's host key. Run `ssh -T -p {TEMPLATE_PORT} -o "
    f"HostKeyAlias={TEMPLATE_HOST_KEY} git@{TEMPLATE_HOST}` once at a terminal, answer `yes` if "
    f"its ED25519 fingerprint is `{TEMPLATE_HOST_KEY_FINGERPRINT}`, then run this command again. "
    "A `Permission denied (publickey)` after you answer is expected."
)
# Each half of the identity Git commits with, and the command that sets it.
IDENTITY = {
    "user.name": 'git config --global user.name "<your name>"',
    "user.email": 'git config --global user.email "<your email>"',
}
# The first Git version that reads configuration from `GIT_CONFIG_COUNT` in its environment.
CONFIGURATION_ENVIRONMENT = (2, 31)


def git(*arguments: str, cwd: Path | None = None, check: bool = True) -> processes.Completed:
    return processes.run("git", *arguments, cwd=cwd, check=check)


def host_key_unconfirmed(stderr: str) -> bool:
    """Whether ssh refused GitHub because known_hosts doesn't hold its key yet."""
    return "host key verification failed" in stderr.casefold()


def explained(message: str, stderr: str) -> str:
    """``message``, followed by what fixes a failure of template access that ``stderr``
    describes: a host key to confirm, or what the network must allow."""
    if host_key_unconfirmed(stderr):
        fix = CONFIRM_HOST_KEY
    elif TEMPLATE_BLOCKED.search(stderr):
        fix = ALLOW
    else:
        return message
    return f"{message}{'' if message.endswith('.') else '.'} {fix}"


def remote_git(
    *arguments: str,
    cwd: Path | None = None,
    answer: Callable[[processes.Completed], bool] | None = None,
) -> processes.Completed:
    """Run a Git command that reaches a remote, retrying a failure that looks temporary. A
    failure ``answer`` accepts is the remote's answer and is returned as it is. A temporary one,
    such as a dropped connection, is retried after a wait, up to three times."""
    # Messages name the Git subcommand, skipping a leading `-c` setting or `--git-dir`.
    command = arguments[2:] if arguments[:1] in (("-c",), ("--git-dir",)) else arguments
    retried = 0
    while True:
        found = git(*arguments, cwd=cwd, check=False)
        if found.ok or (answer is not None and answer(found)):
            return found
        temporary = None if UNREACHABLE.search(found.stderr) else transient.classify(found.stderr)
        if not transient.retries(temporary, retried, label=f"git {command[0]}"):
            break
        retried += 1
    words = " ".join(("git", *command[:2]))
    message = explained(
        transient.exhausted(f"{words} failed: {found.first_error_line()}", temporary, retried),
        found.stderr,
    )
    if temporary is not None:
        raise Stop("failed", message, reason="transient")
    raise failed(message)


def require_configuration_environment() -> None:
    """Stop unless Git is 2.31 or newer, the first that reads configuration from
    `GIT_CONFIG_COUNT`; an older Git ignores it silently."""
    found = git("--version").stdout.strip()
    match = re.search(r"(\d+)\.(\d+)(?:\.\d+)?", found)
    if match is None or (int(match.group(1)), int(match.group(2))) < CONFIGURATION_ENVIRONMENT:
        version = match.group(0) if match else found or "unknown"
        raise failed(
            f"Git {version} is older than 2.31, the first Git that takes template access from "
            "dp-instance. Install Git 2.31 or newer, then run the command again."
        )


def pass_configuration(entries: list[tuple[str, str]]) -> None:
    """Pass these Git configuration entries to every tool dp-instance starts from now on."""
    if entries:
        require_configuration_environment()
    processes.configure_git(entries)


def extended_length(folder: str | os.PathLike[str]) -> str:
    """The folder's absolute path, in extended-length form on Windows (`\\\\?\\C:\\...` or
    `\\\\?\\UNC\\server\\share\\...`), which Windows' file functions accept beyond 260
    characters whether long paths are on or off."""
    if sys.platform != "win32":
        return os.path.abspath(folder)
    path = ntpath.abspath(folder)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def remove(folder: Path) -> None:
    """Remove one of dp-instance's own folders, such as a fetched source and its environment, if
    it exists. It goes through the extended-length path, so on Windows a file deeper than 260
    characters goes too. Git's object files are read only, which Windows won't delete until they
    are made writable."""

    def writable(function: Callable[[str], object], path: str, _: BaseException) -> None:
        os.chmod(path, stat.S_IWRITE)
        function(path)

    if folder.exists():
        shutil.rmtree(extended_length(folder), onexc=writable)


def is_checkout_root(path: Path) -> bool:
    """Whether ``path`` is the top of a Git checkout (a clone or a linked worktree)."""
    if not (path / ".git").exists():
        return False
    found = git("rev-parse", "--show-toplevel", cwd=path, check=False)
    return found.ok and Path(found.stdout.strip()).resolve() == path.resolve()


def head(path: Path) -> str:
    return git("rev-parse", "HEAD", cwd=path).stdout.strip()


def cherry_pick(path: Path, picked: Sequence[str]) -> str | None:
    """Apply ``picked`` in order on the checked-out branch, each keeping its author and message;
    the commit that doesn't apply, with the branch as it was before it, or None."""
    for commit in picked:
        found = git(
            "cherry-pick",
            "--allow-empty",
            "--keep-redundant-commits",
            commit,
            cwd=path,
            check=False,
        )
        if not found.ok:
            git("cherry-pick", "--abort", cwd=path, check=False)
            return commit
    return None


def tree(path: Path, commit: str) -> str:
    """A commit's content, whatever its time, message or signature."""
    return git("rev-parse", f"{commit}^{{tree}}", cwd=path).stdout.strip()


def commit_of(path: Path) -> str | None:
    """The checked-out commit, or None in a repository with none, such as one an interrupted
    fetch left."""
    found = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}", cwd=path, check=False)
    return (found.stdout.strip() or None) if found.ok else None


def incomplete(path: Path) -> str | None:
    """Why a checkout isn't whole, as an interrupted clone leaves it; None when it is whole,
    including a clone of an empty repository."""
    if commit_of(path) is None:
        heads = git("ls-remote", "--heads", "origin", cwd=path, check=False)
        return None if heads.ok and not heads.stdout.strip() else "holds no commit"
    if git("ls-files", "--deleted", "-z", cwd=path).stdout.strip("\0"):
        return "is missing files it tracks"
    return None


def branch(path: Path) -> str | None:
    """The checked-out branch, or None when detached."""
    found = git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=path, check=False)
    return (found.stdout.strip() or None) if found.ok else None


def origin(path: Path) -> str | None:
    """The stored origin URL, not one a workstation's `insteadOf` rule rewrites."""
    found = git("config", "--get", "remote.origin.url", cwd=path, check=False)
    return (found.stdout.strip() or None) if found.ok else None


# What brings a checkout's `main` up to date from any branch, with or without an upstream; a pull
# on another branch would merge `main` into it.
UPDATE_MAIN = "git switch main, then git pull origin main"


def track_main(path: Path) -> None:
    """Make the checkout's `main` track `origin`'s, as a clone's does, so `git pull` brings it up
    to date."""
    # Written as config, since `origin` may hold no `main` until the checkout's first push.
    git("config", "branch.main.remote", "origin", cwd=path)
    git("config", "branch.main.merge", "refs/heads/main", cwd=path)


def author_email(path: Path) -> str | None:
    """The email Git authors a commit with here, from its configuration or environment; None
    when it has none."""
    found = git("var", "GIT_AUTHOR_IDENT", cwd=path, check=False)
    email = re.search(r"<([^>]*)>", found.stdout) if found.ok else None
    return (email.group(1).strip() or None) if email else None


def check_identity(copies: Collection[Path]) -> None:
    """Stop when Git has no name or no email for a commit in one of ``copies``, naming the
    commands that set what is missing."""
    missing = [
        setting
        for setting in IDENTITY
        if not all(_identified(folder, setting) for folder in copies)
    ]
    if missing:
        commands = " and ".join(f"`{IDENTITY[setting]}`" for setting in missing)
        raise failed(
            f"Git has no {' and no '.join(missing)} to commit with. Run {commands}, then run this "
            "command again."
        )


def _identified(path: Path, setting: str) -> bool:
    """Whether Git finds ``setting`` for a commit here, as `git commit` itself looks for it."""
    # Git names only the first half it lacks, so it is given the other.
    given = [part for other in IDENTITY if other != setting for part in ("-c", f"{other}=given")]
    return all(
        git(*given, "var", identity, cwd=path, check=False).ok
        for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")
    )


def show(path: Path, revision: str, file: str) -> str | None:
    """A file's content at a revision, or None when either is missing locally."""
    found = git("show", f"{revision}:{file}", cwd=path, check=False)
    return found.stdout if found.ok else None


def commits(path: Path, upstream: str, head: str) -> list[str]:
    """The commits of ``head`` that ``upstream`` doesn't reach, oldest first."""
    listed = git("rev-list", "--reverse", f"{upstream}..{head}", cwd=path)
    return listed.stdout.split()


def _patch(diff: Iterable[bytes]) -> str:
    """A diff's name, the same for the same change wherever it is made: its exact lines but for
    the line numbers and the blobs they are in."""
    kept = [line for line in diff if line and not line.startswith((b"@@ ", b"index "))]
    return hashlib.sha256(b"\n".join(kept)).hexdigest()


# A diff's bytes, whatever the operator's Git configuration says of one.
DIFF = (
    *("-c", "core.quotePath=true", "-c", "diff.suppressBlankEmpty=false"),
    *("diff-tree", "-p", "--binary"),
)


def patch(path: Path, base: str, revision: str) -> str:
    """The patch of what ``revision`` changes since ``base``."""
    diff = processes.output("git", *DIFF, base, revision, cwd=path)
    if diff is None:
        raise failed(f"git diff-tree failed in {path}.")
    return _patch(diff.split(b"\n"))


def patches(path: Path, commits: Sequence[str]) -> dict[str, str]:
    """Each commit's patch, exact to the byte: Git's own patch ID leaves whitespace out."""
    listed = "".join(f"{commit}\n" for commit in commits).encode()
    found = processes.output("git", *DIFF, "--root", "--stdin", cwd=path, input=listed)
    if found is None:
        raise failed(f"git diff-tree failed in {path}.")
    diffs: dict[str, list[bytes]] = {commit: [] for commit in commits}
    diff: list[bytes] = []
    names = {commit.encode(): commit for commit in commits}
    for line in found.split(b"\n"):
        # Each commit's diff follows its name, which no line of a diff is.
        if line in names:
            diff = diffs[names[line]]
        else:
            diff.append(line)
    return {commit: _patch(lines) for commit, lines in diffs.items()}


def unmerged(path: Path, upstream: str, head: str, skip: Collection[str] = ()) -> list[str]:
    """The commits of ``head`` that ``upstream`` lacks, oldest first, leaving out merge commits
    and those of ``skip``, which count as absent.

    It drops commits ``upstream`` already holds some other way: every commit up to the newest at
    which ``upstream`` holds every file they touch, as a squash merge leaves them; one whose exact
    patch ``upstream`` has, one for one, as a rebase or a single commit's squash leaves it; and one
    whose every file it holds as the commit leaves it. A commit that touches a file an earlier one
    kept touches goes with it, since it may undo it.
    """
    listed = [commit for commit in commits(path, upstream, head) if commit not in skip]
    if not listed:
        return []
    touched = {commit: files_of(path, commit) for commit in listed}
    differs = {commit: changed_files(path, commit, upstream) for commit in listed}
    squashed, seen = 0, set[str]()
    for index, commit in enumerate(listed):
        seen |= touched[commit]
        if not seen & differs[commit]:
            squashed = index + 1
    # Only a commit of `upstream` that touches one of those files can hold one of these patches.
    paths = "".join(f"{name}\n" for name in sorted(seen))
    limited = ("--no-merges", "--full-history", f"{head}..{upstream}", "--stdin")
    theirs = []
    if seen:
        named = processes.run(
            "git", "--literal-pathspecs", "rev-list", *limited, cwd=path, input=f"--\n{paths}"
        )
        theirs = named.stdout.split()
    held = Counter(patches(path, theirs).values())
    mine = patches(path, listed)
    kept, undoes = [], set[str]()
    for index, commit in enumerate(listed):
        matched = held[mine[commit]] > 0
        if matched:
            held[mine[commit]] -= 1
        same = index < squashed or matched or not touched[commit] & differs[commit]
        if touched[commit] & undoes or not same:
            kept.append(commit)
            undoes |= touched[commit]
    return kept


def reaches(path: Path, head: str, commit: str) -> bool:
    """Whether ``head`` holds ``commit`` itself."""
    return git("merge-base", "--is-ancestor", commit, head, cwd=path, check=False).ok


def changed_files(path: Path, *revisions: str) -> set[str]:
    """Each file that differs; a moved file is both its old name and its new one."""
    listed = git("diff", "--name-only", "--no-renames", "-z", *revisions, cwd=path).stdout
    return set(listed.split("\0")) - {""}


def only_in_merges(path: Path, main: str, head: str, change: str) -> list[tuple[str, str]]:
    """Each file a merge of ``head`` that ``main`` lacks changed itself, and that neither
    ``change`` nor ``main`` holds as ``head`` does."""
    merges = git("rev-list", "--reverse", "--merges", f"{main}..{head}", cwd=path).stdout.split()
    differs = (
        changed_files(path, change, head) & changed_files(path, main, head) if merges else set()
    )
    found = []
    for merge in merges if differs else ():
        each = ("diff-tree", "--no-commit-id", "-r")
        named = git(*each, "-c", "--name-only", "-z", merge, cwd=path).stdout.split("\0")
        for file in sorted(differs & set(named)):
            # Git's dense diff leaves out what the merge took from either side.
            own = git("--literal-pathspecs", *each, "--cc", "-p", merge, "--", file, cwd=path)
            if own.stdout:
                found.append((merge, file))
    return found


def files_of(path: Path, commit: str) -> set[str]:
    """Each file a commit changes."""
    listed = git(
        "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", commit, cwd=path
    ).stdout
    return set(listed.split("\0")) - {""}


def branches(copies: Mapping[str, Path], branch: str) -> dict[str, str]:
    """The commit each copy last fetched of a branch of its origin, where its origin has it."""
    found = {}
    for key, copy in copies.items():
        name = f"refs/remotes/origin/{branch}"
        held = git("rev-parse", "--verify", "--quiet", name, cwd=copy, check=False)
        if held.ok:
            found[key] = held.stdout.strip()
    return found


def remote_branches(path: Path, prefix: str) -> list[str]:
    """Each branch of the copy's origin, as last fetched, whose name starts with ``prefix``."""
    listed = git(
        "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/", cwd=path
    ).stdout
    return [name for name in listed.split("\n") if name.startswith(prefix)]


def first_parents(path: Path, base: str, head: str) -> list[tuple[str, str]]:
    """The commits ``head`` has that ``base`` doesn't, oldest first, a merge as one; each with its
    subject."""
    listed = git(
        "log", "--first-parent", "--reverse", "--format=%H %s", f"{base}..{head}", cwd=path
    ).stdout
    return [(line[:40], line[41:]) for line in listed.split("\n") if line]


def remote_refs(url: str, *patterns: str) -> dict[str, str]:
    """`git ls-remote`: each matching ref and the object it names, peeled for annotated tags."""
    found = remote_git("ls-remote", url, *patterns)
    refs: dict[str, str] = {}
    for line in found.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if not name:
            continue
        if name.endswith("^{}"):
            refs[name.removesuffix("^{}")] = sha
        else:
            refs.setdefault(name, sha)
    return refs


def parse_repository_url(url: str) -> tuple[str, str]:
    """A GitHub HTTPS or SSH URL's host and OWNER/REPOSITORY, without `.git`."""
    if url.startswith("git@"):
        match = re.fullmatch(r"git@([A-Za-z0-9.-]+):(.+)", url)
        if not match:
            raise failed(f"{url} isn't a repository URL dp-instance reads.")
        host, path = match.groups()
    else:
        parsed = urlsplit(url)
        if parsed.scheme == "file":
            return "", parsed.path.removesuffix(".git").rstrip("/")
        if parsed.scheme not in {"https", "ssh"} or not parsed.hostname:
            raise failed(f"{url} isn't a repository URL dp-instance reads.")
        host, path = parsed.hostname, parsed.path.lstrip("/")
    path = path.removesuffix(".git").rstrip("/")
    return host.lower(), path


def repository_name(url: str) -> str:
    return parse_repository_url(url)[1].rsplit("/", 1)[-1]


def pull_request_repository(url: str) -> str | None:
    """The repository a GitHub pull request's URL, `https://<host>/<owner>/<name>/pull/<number>`,
    is in, as its HTTPS URL; None for any other URL."""
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    if parsed.scheme != "https" or not parsed.hostname or len(parts) != 4 or parts[2] != "pull":
        return None
    return f"https://{parsed.hostname}/{parts[0]}/{parts[1]}"


def same_repository(first: str, second: str) -> bool:
    """Whether two URLs name the same repository, whatever their protocol or SSH alias."""
    return parse_repository_url(first)[1].casefold() == parse_repository_url(second)[1].casefold()


def counterpart_url(url: str, *, development: bool) -> str:
    """The clone URL of a template's other repository, as the engine derives it: its Development
    Repository (`<name>-dev`), or back to its Release Repository. An SSH host alias other than
    github.com takes the same `-dev` suffix, as template access names it."""
    host, path = parse_repository_url(url)
    name = path.removesuffix(DEVELOPMENT_SUFFIX)
    target = name + DEVELOPMENT_SUFFIX if development else name
    if url.startswith("file:"):
        return f"file://{target}.git"
    if url.startswith("git@"):
        alias = host.removesuffix(DEVELOPMENT_SUFFIX)
        if host != "github.com":
            alias = alias + DEVELOPMENT_SUFFIX if development else alias
        return f"git@{alias}:{target}.git"
    return f"https://{host}/{target}.git"


def fetch_commit(destination: Path, url: str, commit: str) -> None:
    """A checkout of exactly one commit, fetched shallowly with the instance's own access."""
    if not COMMIT.fullmatch(commit):
        raise failed(f"{commit} isn't a full commit SHA.")
    destination.mkdir(parents=True, exist_ok=True)
    if not (destination / ".git").exists():
        git("init", "--quiet", cwd=destination)
    remote_git("fetch", "--quiet", "--depth=1", "--no-tags", url, commit, cwd=destination)
    git(
        "-c", "advice.detachedHead=false", "checkout", "--quiet", "--force", commit, cwd=destination
    )
