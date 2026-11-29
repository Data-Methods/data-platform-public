"""dp-instance's own folders for each Component Repository: your checkout is only an input.

    .dp-instance/prepare/<hash>/    the change's branch, which `prepare` builds
    .dp-instance/plan/<hash>/       what `plan` plans: the local change, the open
                                    change's branch, or `origin/main`
    .dp-instance/apply/<hash>/      `origin/main`, which `apply` runs and `status` reads under
                                    the run lock
    .dp-instance/src/<hash>/        the repository's template source at an upgrade's target
    .dp-instance/preflight/<hash>/  `origin/main`, which `preflight` checks; under another hash,
                                    the template source `preflight --to` runs from, kept apart
                                    from `src/`, which a running prepare owns

Except the template sources, each is a clone of the checkout with its objects hard-linked. It
takes the checkout's origin URL and carried Git configuration (`CARRIED`) again each time it is
used. It keeps its environment between commands and is brought to its commit with Git alone, so
what a step leaves untracked goes, while what Git ignores, such as the environment, Terraform's
providers and the engine's machine-local files, stays.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from . import generated, gitops, transient
from .instance import Instance, Mapped, SourceRecord
from .outcome import failed

PREPARE = "prepare"
PLAN = "plan"
APPLY = "apply"
SOURCE = "src"
PREFLIGHT = "preflight"
OWN = (PREPARE, PLAN, APPLY, SOURCE, PREFLIGHT)
# What an earlier dp-instance kept, for its drift check and the version `self update --to`
# pinned, which `tidy` removes.
RETIRED = ("applied", "drift-times.json", "pinned.json")
# The checkout's Git configuration a copy carries: identity, sign-in, GitHub access, signing,
# includes and Windows long paths.
CARRIED = (
    r"^(user\.|credential\.|gpg\.|http\.|include\.|includeif\.|commit\.gpgsign$|tag\.gpgsign$"
    r"|core\.longpaths$|core\.sshcommand$)"
)


def clone(instance: Instance, kind: str, mapped: Mapped) -> Path:
    """The repository's copy of this kind, cloned from its checkout the first time, with the
    checkout's origin URL and carried configuration."""
    folder = instance.own(kind, mapped.template or mapped.name)
    if not gitops.is_checkout_root(folder):
        gitops.remove(folder)
        folder.parent.mkdir(parents=True, exist_ok=True)
        gitops.git("clone", "--quiet", "--no-checkout", str(mapped.path), str(folder))
    gitops.git(
        "remote", "set-url", "origin", gitops.origin(mapped.path) or mapped.remote, cwd=folder
    )
    carry(mapped.path, folder)
    return folder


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

    It fetches the commit from its origin when the copy lacks it, and checks out a branch because
    the engine's checks need one.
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
        raise Missing(gitops.origin(folder) or str(folder), commit)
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


class Missing(Exception):
    """A commit the copy's origin doesn't have."""

    def __init__(self, origin: str, commit: str):
        super().__init__(f"{origin} has no commit {commit}")
        self.origin, self.commit = origin, commit


# GitHub's answer, over HTTPS and SSH alike, to a fetch of a repository it doesn't have.
NOT_FOUND = "repository not found"


def main_of(instance: Instance, mapped: Mapped, kind: str = APPLY) -> str:
    """The commit `main` holds on GitHub, fetched into the repository's copy of this kind.

    A repository whose origin has no `main` yet, such as one that joins before its first push,
    gives its checkout's own `main`, which that push sends. A repository GitHub says it doesn't
    have, whose checkout never had an `origin/main`, counts as one with no `main` yet: its copy
    drops every branch of its origin and points `origin` at the URL the map holds. Any other
    failed fetch stops.
    """
    folder = clone(instance, kind, mapped)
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
        raise failed(f"{mapped.stored} has no main, on GitHub or in its checkout, to apply.")
    gitops.git("fetch", "--quiet", str(mapped.path), "main", cwd=folder)
    return local.stdout.strip()


def fetched_before(checkout: Path) -> bool:
    """Whether the checkout or copy has its origin's `main`, as it has once it was ever fetched."""
    found = gitops.git(
        "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", cwd=checkout, check=False
    )
    return found.ok


def at(instance: Instance, kind: str, mapped: Mapped, commit: str) -> Path:
    """The repository's copy of this kind at ``commit``, on `main`; a commit its origin doesn't
    have stops."""
    try:
        return checkout(clone(instance, kind, mapped), commit)
    except Missing as missing:
        raise failed(f"{missing}; nothing has changed.") from None


def mains(instance: Instance, kind: str = APPLY) -> tuple[dict[str, str], dict[str, Path]]:
    """Each mapped Component Repository's `main` on GitHub, and its copy of this kind at it."""
    commits = {key: main_of(instance, mapped, kind) for key, mapped in instance.components.items()}
    copies = {
        key: at(instance, kind, instance.components[key], commit) for key, commit in commits.items()
    }
    return commits, copies


def preflight_source(instance: Instance, repository: str) -> Path:
    """The repository's template source at `preflight --to`'s target.

    It sits in `preflight/` under the hash of another name, so it is no deeper than the copy and
    stays apart from `src/`.
    """
    return instance.own(PREFLIGHT, f"{repository}/{SOURCE}")


def records(copies: dict[str, Path]) -> dict[str, SourceRecord]:
    """Each copy's template source record."""
    found = {}
    for key, copy in copies.items():
        recorded = SourceRecord.read(copy)
        if recorded is None:
            raise failed(f"{key}'s main has no template source record.")
        found[key] = recorded
    return found


def tidy(instance: Instance, say: Callable[[str], None]) -> None:
    """Remove every folder of dp-instance's own that nothing uses, such as a repository's the map
    no longer holds.

    What an earlier dp-instance kept for its drift check is named first, as it can take a while
    to remove. What Windows holds open is removed next time.
    """
    kept = {
        found.name
        for key in instance.components
        for found in (instance.own(APPLY, key), preflight_source(instance, key))
    }
    found = [instance.state / name for name in RETIRED]
    for item in found:
        if item.is_dir():
            say(
                f"Removing {instance.state.name}/{item.name}/, which an earlier dp-instance kept and "
                "nothing reads."
            )
    for kind in OWN:
        folder = instance.state / kind
        if folder.is_dir():
            found += [item for item in folder.iterdir() if item.name not in kept]
    for item in found:
        try:
            if item.is_file():
                item.unlink()
            else:
                gitops.remove(item)
        except OSError:
            continue


def edits(
    instance: Instance,
    commits: dict[str, str],
    branch: str | None = None,
    local: Mapping[str, str] | None = None,
) -> dict[str, tuple[list[str], int]]:
    """Each Component Repository whose checkout has uncommitted files or commits GitHub's `main`
    lacks, with those files and how many commits.

    Commits are counted by the rule `prepare` takes them by, leaving out those an upgrade
    generated, and those that the open change's branch, ``branch``, or the local change, whose
    commits ``local`` names, already holds, a squash-merged branch's included.
    """
    found = {}
    for key, item in instance.components.items():
        files = gitops.uncommitted(item.path, untracked=True)
        ahead = 0
        if key in commits:
            copy = instance.own(APPLY, key)
            gitops.git("fetch", "--quiet", str(item.path), "HEAD", cwd=copy)
            on_github = gitops.branches({key: copy}, branch) if branch else {}
            holders = [held[key] for held in (on_github, local or {}) if key in held]
            taken = gitops.commits(copy, commits[key], "FETCH_HEAD")
            for holder in holders or [commits[key]]:
                lacks = gitops.unmerged(copy, holder, "FETCH_HEAD")
                taken = [commit for commit in taken if commit in lacks]
            ahead = len(generated.yours(copy, taken, commits[key], "FETCH_HEAD"))
        if files or ahead:
            found[key] = (files, ahead)
    return found
