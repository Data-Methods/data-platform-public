"""The instance's branches as GitHub holds them: dp-instance's own, named from what `prepare`
builds, and the commits on one of them that dp-instance didn't write.

dp-instance reads branches from GitHub, never from a checkout: a branch is planned as its
repositories' copies fetched it. Each repository has at most one dp-instance branch open: a
repository holds one template, so an upgrade and a template's source never meet in it.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from rich.text import Text

from . import generated, github, gitops
from .manifest import Manifest

# How each of dp-instance's own branches starts, which nobody else commits to.
OWN_PREFIX = "platform-"


def upgrade_branch(version: str) -> str:
    """The branch of an upgrade to ``version``, or a candidate of it: `platform-<version>`."""
    return f"{OWN_PREFIX}{version}"


def source_branch(template: str) -> str:
    """The branch of a template's source: `platform-source/<template>`."""
    return f"{OWN_PREFIX}source/{template}"


def open_dp_instance(folder: Path, url: str) -> list[dict]:
    """The open pull requests of dp-instance's own branches in the repository at ``url``, each
    with its author's login. Each branch the copy at ``folder`` last fetched is asked for by
    name, so none is missed however many other pull requests are open."""
    return [
        item
        for branch in gitops.remote_branches(folder, OWN_PREFIX)
        for item in github.pulls(folder, url, state="open", head=branch)
    ]


def foreign(copy: Path, main: str, head: str) -> list[str]:
    """The commits of ``head`` that `main` lacks and dp-instance didn't write: a commit not
    generated, or changed since, and a merge with changes of its own. A merge of `main` alone
    is dp-instance's to discard."""
    ahead = gitops.unmerged(copy, main, head)
    written = generated.read(copy, ahead)
    own = [commit for commit in ahead if commit not in written or not written[commit].unchanged]
    merges = [merge for merge, _ in gitops.only_in_merges(copy, main, head, main)]
    return list(dict.fromkeys([*own, *merges]))


def foreign_said(copy: Path, repository: str, commits: list[str]) -> list[str]:
    """Each foreign commit's line: its repository, short commit, subject and author."""
    return [
        f"{repository}  "
        + gitops.git(
            "log", "-1", "--abbrev=12", "--format=%h %s, by %an", commit, cwd=copy
        ).stdout.strip()
        for commit in commits
    ]


def view(
    release: Manifest,
    copies: Mapping[str, Path],
    commits: Mapping[str, str],
    mains: Mapping[str, str],
    named: Mapping[str, str],
) -> list[Text]:
    """What a plan takes in place of `main`: a row for each component of a repository not at
    `main`, from its branch, as ``named`` names it, then how many other components stay at
    `main`."""
    rows = []
    others = 0
    for repository in release.order:
        key = repository.key
        if key not in copies:
            continue
        for component in repository.components:
            if commits.get(key, mains[key]) == mains[key]:
                others += 1
                continue
            rows.append(
                f"{component.key}  main {mains[key][:7]} -> {named[key]} {commits[key][:7]}"
            )
    if others:
        rows.append(f"{others} other component{'' if others == 1 else 's'} at main")
    return [Text(row) for row in rows]
