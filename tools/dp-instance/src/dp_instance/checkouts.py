"""What a prepare leaves in your checkouts: its result, as `dp-instance/change`.

It is a remote-tracking ref, as `git fetch` writes `origin/main`, so no file and no branch moves
until you say to switch. `switch` then puts the checkout on a branch named as the change, which
it never does over a commit the result doesn't hold.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from . import generated, gitops

CHANGE = "dp-instance/change"
REF = f"refs/remotes/{CHANGE}"


def show(checkout: Path, copy: Path, branch: str) -> str | None:
    """Bring ``branch`` of the prepare copy into the checkout as `dp-instance/change`; what Git
    said when it refused."""
    found = gitops.git(
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-write-fetch-head",
        str(copy),
        f"+refs/heads/{branch}:{REF}",
        cwd=checkout,
        check=False,
    )
    return None if found.ok else found.first_error_line()


def clear(checkout: Path) -> str | None:
    """Remove `dp-instance/change` from the checkout, if it is there; what Git said when it
    refused."""
    found = gitops.git("update-ref", "-d", REF, cwd=checkout, check=False)
    return None if found.ok else found.first_error_line()


def differs(checkout: Path) -> bool:
    """Whether the checkout's files, as committed, aren't those of `dp-instance/change`."""
    return gitops.tree(checkout, "HEAD") != gitops.tree(checkout, REF)


def why_left(
    checkout: Path, repository: str, branch: str, edited: bool, merged: Callable[[str], bool]
) -> str | None:
    """Why the checkout isn't offered the switch to ``branch``; None when it is. ``merged`` tells a
    commit a merged pull request took."""
    found = gitops.git(
        "for-each-ref",
        "--format=%(objectname) %(worktreepath)",
        f"refs/heads/{branch}",
        cwd=checkout,
    )
    commit, _, worktree = found.stdout.strip().partition(" ")
    if commit and holds_more(checkout, REF, commit, merged):
        return f"{repository}'s branch {branch} holds commits this change doesn't, so it's left as it is."
    if edited:
        return f"{repository} has edits this change leaves out, so it's left as it is."
    # Git before 2.44 moves a branch another worktree has, without a word.
    if worktree and Path(worktree).resolve() != checkout.resolve():
        return f"{repository}'s branch {branch} is in another worktree, so it's left as it is."
    return None


def holds_more(path: Path, upstream: str, commit: str, merged: Callable[[str], bool]) -> bool:
    """Whether the branch at ``commit`` holds what ``upstream`` doesn't: a commit of yours, not one
    an upgrade generated or a merged pull request took, or a merge's own change."""
    missing = gitops.unmerged(path, upstream, commit)
    found = generated.read(path, missing)
    yours = [item for item in missing if item not in found or not found[item].unchanged]
    return any(not merged(item) for item in yours) or bool(
        gitops.only_in_merges(path, upstream, commit, upstream)
    )


def switch(checkout: Path, branch: str) -> str | None:
    """Switch the checkout to ``branch``, at `dp-instance/change`; what Git said when it
    refused, as when another program holds one of its files."""
    found = gitops.git(
        "switch",
        "--quiet",
        "--no-track",
        "--no-overwrite-ignore",
        "-C",
        branch,
        REF,
        cwd=checkout,
        check=False,
    )
    return None if found.ok else found.first_error_line()


def left(why: str) -> str:
    """The lines naming a checkout left as it is, and how to look at the change there."""
    return f"{why} To look at the change:\ngit switch -c <name> {CHANGE}"
