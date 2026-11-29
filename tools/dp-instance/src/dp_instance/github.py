"""The pull requests of a prepared change, through the GitHub CLI and the operator's sign-in.

Each changed repository gets one pull request from the change's branch into `main`. Review and
merge happen on GitHub; `dp-instance` opens and describes the pull requests and reads their state.
Prepare checks the sign-in before it does any work, and opens the pull requests only after its
preview."""

from __future__ import annotations

import json
from pathlib import Path

from . import gitops, processes
from .outcome import failed, waiting

# Each pull request state `gh` reports, and dp-instance's name for it.
STATES = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}
# GitHub's answer for a pull request or a repository it doesn't find.
NOT_FOUND = "could not resolve to a "
# How long `gh auth token` has to answer for one host, in seconds.
SIGNED_IN_SECONDS = 30


def repository(url: str) -> str:
    """`gh`'s `--repo` for a repository's URL: `HOST/OWNER/NAME`."""
    host, path = gitops.parse_repository_url(url)
    return f"{host}/{path}" if host else path


def check_signed_in(folder: Path, urls: list[str]) -> None:
    """Wait unless the GitHub CLI is signed in to every host the repositories at ``urls`` are on.
    `gh auth token` answers without calling GitHub, so the host's other accounts don't affect it.
    The token it prints is a secret and is never read, shown or logged."""
    for host in sorted({gitops.parse_repository_url(url)[0] for url in urls} - {""}):
        found = processes.run(
            "gh",
            "auth",
            "token",
            "--hostname",
            host,
            cwd=folder,
            check=False,
            timeout=SIGNED_IN_SECONDS,
        )
        if found.ok:
            continue
        said = next(
            (line.strip() for line in found.stderr.splitlines() if line.strip()), "no output"
        )
        command = f"gh auth login --hostname {host}"
        raise waiting(
            f"The GitHub CLI isn't signed in to {host}, where the change's pull requests are: "
            f"{said.rstrip('.')}. Run {command}; nothing has changed.",
            command=command,
        )


def _gh(folder: Path, url: str, *arguments: str, body: str | None = None) -> str:
    return processes.run("gh", *arguments, "--repo", repository(url), cwd=folder, input=body).stdout


def open_for(folder: Path, url: str, branch: str) -> dict | None:
    """The open pull request from ``branch`` in the repository at ``url``, `{"number", "url"}`,
    or None."""
    found = json.loads(
        _gh(
            folder,
            url,
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url",
            "--limit",
            "1",
        )
        or "[]"
    )
    return found[0] if found else None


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


def login(folder: Path, url: str) -> str:
    """The login the GitHub CLI is signed in with, on the host of the repository at ``url``."""
    host = gitops.parse_repository_url(url)[0] or "github.com"
    found = processes.run("gh", "api", "user", "--hostname", host, "--jq", ".login", cwd=folder)
    return found.stdout.strip()


def write_description(folder: Path, url: str, body: Path) -> None:
    """Replace the description of the pull request at ``url`` with the file ``body``. `gh` reads
    the file itself because on Windows `gh` is a batch file, which cuts an argument at an `&`."""
    _gh(folder, _where(url), "pr", "edit", url, "--body-file", str(body))


def merged(folder: Path, url: str) -> bool:
    """Whether the pull request at ``url`` merged; one GitHub doesn't find didn't."""
    found = processes.run(
        "gh",
        "pr",
        "view",
        url,
        "--json",
        "state",
        "--repo",
        repository(_where(url)),
        cwd=folder,
        check=False,
    )
    if found.ok:
        return json.loads(found.stdout or "{}").get("state") == "MERGED"
    if NOT_FOUND in found.stderr.lower():
        return False
    raise failed(f"gh pr view {url} failed: {found.first_error_line()}. Nothing has changed.")


def state(folder: Path, url: str) -> str:
    """A pull request's state, by its URL: open, merged or closed."""
    found = json.loads(_gh(folder, _where(url), "pr", "view", url, "--json", "state") or "{}").get(
        "state"
    )
    if found not in STATES:
        raise failed(f"gh pr view {url} named no state dp-instance reads.")
    return STATES[found]
