"""The instance's pull requests, through the GitHub CLI and the operator's sign-in.

`prepare --open-prs` opens one pull request per repository from its own branch into `main`, and
closes its own where a build no longer changes the repository; people open theirs. Review and merge
happen on GitHub. dp-instance lists the pull requests of each repository, reads their state, turns
on GitHub's auto-merge when asked, and writes a plan in a comment of its own on each."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import gitops, processes
from .description import PLAN_START
from .instance import SOURCE_RECORD
from .outcome import Stop, failed, waiting

# Each pull request state `gh` reports, and dp-instance's name for it.
STATES = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}
# The GitHub CLI's exit code for a command that needs a sign-in it doesn't have.
SIGNED_OUT = 4
# How long the sign-in check has to answer for one host, in seconds.
SIGNED_IN_SECONDS = 30
# How GitHub's compare says one commit stands to another, and how long it has to answer.
COMPARED = ("ahead", "behind", "diverged", "identical")
COMPARE_SECONDS = 30
# GitHub's answer to a compare of two commits that share no history, as a branch and a commit a
# Template Release or a candidate was built as, and how `compare` says it.
NO_ANCESTOR = "no common ancestor"
UNRELATED = "unrelated"


def repository(url: str) -> str:
    """`gh`'s `--repo` for a repository's URL: `HOST/OWNER/NAME`."""
    host, path = gitops.parse_repository_url(url)
    return f"{host}/{path}" if host else path


def _host(url: str) -> str:
    return gitops.parse_repository_url(url)[0] or "github.com"


class SignedOut(Stop):
    """A GitHub CLI call refused for want of a sign-in on ``host``, in ``said``'s words; ``done``
    says what the command changed before it."""

    def __init__(self, host: str, said: str, done: str = "nothing has changed"):
        self.host, self.said = host, said
        command = f"gh auth login --hostname {host}"
        stop = waiting(
            f"The GitHub CLI isn't signed in to {host}, where the instance's pull requests are: "
            f"{said.rstrip('.')}. Run {command}; {done}.",
            command=command,
        )
        super().__init__(stop.status, stop.message, **stop.detail)

    def after(self, done: str) -> SignedOut:
        """The same stop, for a command that changed ``done`` before it."""
        return SignedOut(self.host, self.said, done)


def _run(
    folder: Path,
    host: str,
    *arguments: str,
    body: str | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> processes.Completed:
    """Run the GitHub CLI on ``host``; a call it refuses for want of a sign-in stops the command
    naming the sign-in. The first call of each command only reads, so nothing has changed when
    the sign-in is missing from the start; a caller that writes before a later call says what it
    changed (`SignedOut.after`)."""
    found = processes.run("gh", *arguments, cwd=folder, input=body, check=False, timeout=timeout)
    if found.code == SIGNED_OUT:
        raise SignedOut(host, found.first_error_line())
    if check and not found.ok:
        raise failed(f"gh {' '.join(arguments[:2])} failed: {found.first_error_line()}")
    return found


def viewer(folder: Path, host: str) -> str:
    """The login the GitHub CLI is signed in with on ``host``."""
    found = _run(
        folder, host, "api", "user", "--hostname", host, "--jq", ".login", timeout=SIGNED_IN_SECONDS
    )
    return found.stdout.strip()


def check_signed_in(folder: Path, urls: list[str]) -> dict[str, str]:
    """Wait unless the GitHub CLI is signed in to every host the repositories at ``urls`` are on,
    as GitHub answers who is signed in: the login on each host."""
    hosts = sorted({gitops.parse_repository_url(url)[0] for url in urls} - {""})
    return {host: viewer(folder, host) for host in hosts}


@dataclass(frozen=True)
class Author:
    """Who made a commit: the GitHub login, empty when GitHub knows none, and the Git author's
    name and email."""

    login: str
    name: str
    email: str


def last_author(folder: Path, url: str) -> Author:
    """Who made the last commit on `main` of the repository at ``url`` that touched its template
    source record."""
    host, path = _host(url), gitops.parse_repository_url(url)[1]
    found = _run(
        folder,
        host,
        "api",
        f"repos/{path}/commits?sha=main&path={SOURCE_RECORD.as_posix()}&per_page=1",
        "--hostname",
        host,
        "--jq",
        '.[0] | [.author.login // "", .commit.author.name // "", .commit.author.email // ""] | @tsv',
    )
    login, name, email = [*found.stdout.rstrip("\r\n").split("\t"), "", "", ""][:3]
    return Author(login.strip(), name.strip(), email.strip())


def _gh(folder: Path, url: str, *arguments: str, body: str | None = None) -> str:
    return _run(folder, _host(url), *arguments, "--repo", repository(url), body=body).stdout


def pulls(
    folder: Path, url: str, *, state: str, head: str | None = None, limit: int = 100
) -> list[dict]:
    """The pull requests of the repository at ``url`` in ``state``, `open` or `all`, and with
    ``head`` only those of that branch: each `{"number", "url", "state", "branch", "head", "base",
    "merge_commit", "author"}`, newest first. A fork's pull request is left out, since its branch
    isn't the repository's."""
    fields = (
        "number,url,state,headRefName,headRefOid,baseRefName,mergeCommit,isCrossRepository,author"
    )
    named = ("--head", head) if head is not None else ()
    listed = _gh(
        folder,
        url,
        "pr",
        "list",
        "--state",
        state,
        *named,
        "--json",
        fields,
        "--limit",
        str(limit),
    )
    found = json.loads(listed or "[]")
    if not isinstance(found, list):
        raise failed(f"gh pr list named no pull requests dp-instance reads in {url}.")
    return [
        {
            "number": item["number"],
            "url": item["url"],
            "state": STATES.get(str(item.get("state")), "open"),
            "branch": item["headRefName"],
            "head": item.get("headRefOid"),
            "base": item.get("baseRefName"),
            "merge_commit": (item.get("mergeCommit") or {}).get("oid"),
            "author": (item.get("author") or {}).get("login") or "",
        }
        for item in found
        if isinstance(item, dict) and not item.get("isCrossRepository")
    ]


def create(folder: Path, url: str, branch: str, title: str, body: str) -> dict:
    """Open a pull request from ``branch`` into `main`: `{"number", "url"}`."""
    created = _gh(
        folder,
        url,
        "pr",
        "create",
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        title,
        "--body-file",
        "-",
        body=body,
    ).strip()
    number = created.rsplit("/", 1)[-1]
    if not number.isdigit():
        raise failed(f"gh pr create named no pull request: {created or 'nothing'}.")
    return {"number": int(number), "url": created}


def describe(folder: Path, url: str, number: int, title: str, body: str) -> None:
    _gh(folder, url, "pr", "edit", str(number), "--title", title, "--body-file", "-", body=body)


def close(folder: Path, url: str, number: int, body: str) -> None:
    """Close a pull request with a comment saying why, and delete its branch."""
    _gh(folder, url, "pr", "close", str(number), "--comment", body, "--delete-branch")


def auto_merge(folder: Path, url: str) -> None:
    """Turn on GitHub's auto-merge, squash, on the pull request at ``url``."""
    _gh(folder, _where(url), "pr", "merge", url, "--auto", "--squash")


def _where(url: str) -> str:
    """The repository of the pull request at ``url``."""
    where = gitops.pull_request_repository(url)
    if where is None:
        raise failed(f"{url} isn't a pull request's URL dp-instance reads.")
    return where


def pull_request(folder: Path, url: str) -> dict:
    """A pull request as GitHub holds it, by its URL: its state, its branch's commit, its
    description and its author's login."""
    fields = "state,headRefOid,body,author,mergeCommit"
    found = json.loads(_gh(folder, _where(url), "pr", "view", url, "--json", fields) or "{}")
    if found.get("state") not in STATES:
        raise failed(f"gh pr view {url} named no state dp-instance reads.")
    return {
        "state": STATES[found["state"]],
        "head": found.get("headRefOid"),
        "body": found.get("body") or "",
        "author": (found.get("author") or {}).get("login") or "",
        "merge_commit": (found.get("mergeCommit") or {}).get("oid"),
    }


def compare(folder: Path, url: str, base: str, head: str) -> tuple[str, int]:
    """How ``head`` stands to ``base`` in the repository at ``url``, as GitHub's compare says it,
    `ahead`, `behind`, `diverged` or `identical`, and how many of ``base``'s commits it lacks;
    `unrelated`, lacking none, for two commits that share no history."""
    host, path = _host(url), gitops.parse_repository_url(url)[1]
    arguments = ("api", f"repos/{path}/compare/{base}...{head}", "--hostname", host)
    answered = _run(
        folder,
        host,
        *arguments,
        "--jq",
        ".status,.behind_by",
        check=False,
        timeout=COMPARE_SECONDS,
    )
    if not answered.ok:
        if NO_ANCESTOR in answered.stderr.lower():
            return UNRELATED, 0
        raise failed(f"gh {' '.join(arguments[:2])} failed: {answered.first_error_line()}")
    found = answered.stdout.split()
    if len(found) != 2 or found[0] not in COMPARED or not found[1].isdigit():
        raise failed(f"gh api named no compare of {head} with {base} dp-instance reads.")
    return found[0], int(found[1])


def tree(folder: Path, url: str, ref: str) -> tuple[str, str]:
    """The commit ``ref`` names in the repository at ``url``, and its tree, as GitHub holds
    them."""
    host, path = _host(url), gitops.parse_repository_url(url)[1]
    arguments = ("api", f"repos/{path}/commits/{ref}", "--hostname", host)
    answered = _run(
        folder, host, *arguments, "--jq", ".sha,.commit.tree.sha", timeout=COMPARE_SECONDS
    )
    found = answered.stdout.split()
    if len(found) != 2 or not all(gitops.COMMIT.fullmatch(item) for item in found):
        raise failed(f"gh api named no commit of {ref} dp-instance reads.")
    return found[0], found[1]


def plan_comment(folder: Path, url: str) -> int | None:
    """The ID of your own comment holding a plan on the pull request at ``url``; None when there
    is none. Another person's plan comment is never yours to edit."""
    found = json.loads(_gh(folder, _where(url), "pr", "view", url, "--json", "comments") or "{}")
    for item in found.get("comments") or []:
        body = item.get("body") or ""
        if not item.get("viewerDidAuthor") or not body.startswith(PLAN_START):
            continue
        _, marked, number = (item.get("url") or "").rpartition("#issuecomment-")
        if marked and number.isdigit():
            return int(number)
    return None


def comment(folder: Path, url: str, body: Path, existing: int | None) -> None:
    """Write the file ``body`` as a comment on the pull request at ``url``, in place of comment
    ``existing`` when there is one. `gh` reads the file itself because on Windows `gh` is a batch
    file, which cuts an argument at an `&`."""
    where = _where(url)
    if existing is None:
        _gh(folder, where, "pr", "comment", url, "--body-file", str(body))
        return
    host, path = _host(where), gitops.parse_repository_url(where)[1]
    _run(
        folder,
        host,
        "api",
        "--method",
        "PATCH",
        f"repos/{path}/issues/comments/{existing}",
        "--hostname",
        host,
        "-F",
        f"body=@{body}",
    )


def state(folder: Path, url: str) -> str:
    """A pull request's state, by its URL: open, merged or closed."""
    found = json.loads(_gh(folder, _where(url), "pr", "view", url, "--json", "state") or "{}").get(
        "state"
    )
    if found not in STATES:
        raise failed(f"gh pr view {url} named no state dp-instance reads.")
    return STATES[found]
