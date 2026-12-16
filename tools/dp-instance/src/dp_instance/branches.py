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

from . import generated, github, gitops, instance, listing

# How each of dp-instance's own branches starts; a person commits only values under config/ to one.
OWN_PREFIX = "platform-"
# Where a person's commit on a Platform Branch may write: the Platform Configuration.
CONFIG = "config/"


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


def configuration(copy: Path, commit: str) -> bool:
    """Whether a commit dp-instance didn't write is a person's configuration commit: not a merge,
    and changing only files under `config/`, which `prepare` keeps and `plan` plans."""
    parents = gitops.git("rev-list", "--parents", "-n", "1", commit, cwd=copy).stdout.split()
    if len(parents) != 2:
        return False
    named = gitops.git(
        "diff-tree", "--no-commit-id", "-r", "--name-only", "-z", commit, cwd=copy
    ).stdout.split("\0")
    return all(name.startswith(CONFIG) for name in named if name)


def split_foreign(copy: Path, main: str, head: str) -> tuple[list[str], list[str]]:
    """The foreign commits of ``head``: the configuration commits, oldest first, and every
    other."""
    found = foreign(copy, main, head)
    kept = [commit for commit in found if configuration(copy, commit)]
    return kept, [commit for commit in found if commit not in kept]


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
    copies: Mapping[str, Path],
    commits: Mapping[str, str],
    mains: Mapping[str, str],
    named: Mapping[str, str],
) -> list[Text]:
    """What a plan takes in place of `main`: a row for each of the instance's components in a
    repository not at `main`, from its branch, as ``named`` names it, then how many other
    components stay at `main`."""
    rows = []
    others = 0
    listed = instance.listed_components(copies)
    for repository in listing.narrowed(listing.of(copies), listed):
        key = repository.key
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
