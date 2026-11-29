"""Build a change in dp-instance's own copies of the repositories and open its pull requests.

The copies live in `.dp-instance/prepare/`; your checkout is only an input. The change's branch
is `platform-<version>` for an upgrade and `platform-change` for a Configuration Change.

Each repository's branch is built again every time: `main`, what an upgrade writes, then the
commits of the branch your checkout is on that `main` hasn't. Adding to the open change, a
repository whose pull request is open starts from GitHub's branch, rebased onto `main`, in place
of `main`, and others' commits there stay. A commit counts as held
when its patch or its files are, as a squash merge leaves them. A repository GitHub doesn't have
yet starts from its checkout's `main`.

Uncommitted edits in your checkout are left out, unless you agree at a terminal to commit them
to your branch. `prepare` changes your checkout only then and to switch it, when you agree to
look at the files. An upgrade's first build
leaves them out without asking, because its migrate units must run first; a plain `prepare`
adds them afterwards.

An upgrade runs the engine's `upgrade`, from the target's template source, on each repository
not yet at the manifest's commit, and then each component's `migrate` from the copy's own code,
again after your commits. Each runs in a process of its own, in the manifest's order, and
neither asks or commits anything: dp-instance commits what each wrote, one commit per repository
for the upgrade and one per component for its migrate units (`generated`). A branch of yours
that holds the upgrade is taken without asking; commits on any other are included when you say
so, and left out without a terminal. An upgrade is prepared without commits that conflict.

The change is written to `prepared.json` as the prepare ends, and every commit it wrote is
listed once, yours under `From your checkouts:` and its own under `Prepared:`. Each checkout it
touches gets it as `dp-instance/change` (`checkouts`). Nothing is pushed without `--and-open` or
`--update-open`, and a push leases GitHub's branch as last fetched, so it never overwrites what
someone else pushed meanwhile. Each part that opens leaves the local change.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from pathlib import Path

from rich.text import Text

from . import (
    applied,
    checkouts,
    generated,
    github,
    gitops,
    places,
    prepared,
    processes,
    running,
    runs,
    targets,
    template_sources,
)
from .components import Call, Cli, Log
from .description import composed, said_restored, span
from .instance import Instance, Mapped, SourceRecord, listed_release
from .manifest import Manifest
from .outcome import CHANGE, CHANGES, ERROR, NO_CHANGES, Left, Result, Stop, failed
from .record import Record, now, records
from .screen import LABEL, grouped, link
from .session import Session

# Git's answer when a push's lease no longer holds: GitHub's branch moved.
LEASE_REJECTED = re.compile(r"\[rejected\]|stale info|fetch first")
UPGRADE = "upgrade"
MIGRATE = "migrate"
# The headings a prepare ends with, in order, and what its record holds of each repository for them.
FROM_MAIN = "From main:"
FROM_CHECKOUTS = "From your checkouts:"
NO_LONGER = "No longer in the change:"
MERGED = "Already merged, not taken:"
NOT_INCLUDED = "Left out of the upgrade:"
NOT_ADDED = "Not added, part of the change has merged:"
LEFT_OUT = "Left out, not committed:"
ONLY_IN_MERGE = "Left out, only in a merge:"
RESTORED = "Restored over your edits:"
REMOVED = "Removed, your edits discarded:"
PREPARED = "Prepared:"
HEADINGS = (
    FROM_MAIN,
    FROM_CHECKOUTS,
    NO_LONGER,
    MERGED,
    NOT_INCLUDED,
    NOT_ADDED,
    LEFT_OUT,
    ONLY_IN_MERGE,
    RESTORED,
    REMOVED,
    PREPARED,
)
NAMED = (
    "from_main",
    "added",
    "no_longer",
    "already_merged",
    "not_included",
    "not_added",
    "left_out",
    "only_in_merge",
    "restored",
    "removed",
    "committed",
)
# An upgrade's title, before the release it upgrades to, and the commit of your edits.
UPGRADE_TO = "Upgrade to "
EDITS = "Edit configuration"
# How a change's pull requests merge.
TOGETHER = "Merge them together, once every one is approved."
# How a prepare opens its change, or adds to the open one.
AND_OPEN = "--and-open"
UPDATE_OPEN = "--update-open"
# A commit's line, with its author, where it may not be yours.
AUTHORED = ("log", "-1", "--abbrev=12", "--format=%h %s, by %an")
# How a commit a merged pull request took is taken again: as a commit of its own.
TAKE_AGAIN = (
    "To take them again, run `git fetch` and `git rebase --force-rebase --reapply-cherry-picks "
    "origin/main` in the checkout, then prepare again."
)


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _commit_said(item: dict[str, str]) -> str:
    by = f", by {item['by']}" if item.get("by") else ""
    return f"{item['commit'][:12]} {item['subject']}{by}"


def ignored(copy: Path, files: list[str]) -> list[str]:
    """Each of ``files`` the repository ignores and doesn't track, which no commit takes."""
    found = processes.run(
        "git",
        "check-ignore",
        "-z",
        "--stdin",
        cwd=copy,
        input="".join(f"{name}\0" for name in files),
        check=False,
    )
    return [name for name in found.stdout.split("\0") if name]


def commit_files(copy: Path, files: list[str], message: str, template: str) -> str | None:
    """Commit ``files``, written or removed by what ``template`` generates, on the copy's branch;
    the commit, or None when nothing changed.

    Each name is taken literally, never as a pattern.
    """
    if not files:
        return None
    listed = "".join(f"{name}\0" for name in files)
    processes.run(
        "git",
        "--literal-pathspecs",
        "add",
        "--all",
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
        cwd=copy,
        input=listed,
    )
    if gitops.git("diff", "--cached", "--quiet", cwd=copy, check=False).ok:
        return None
    trailer = generated.trailer(copy, template)
    processes.run("git", "commit", "--quiet", "--message", message, "--message", trailer, cwd=copy)
    return gitops.head(copy)


@dataclass(frozen=True)
class Read:
    """What a prepare read before it built: the open change, each of its pull requests' state by
    its URL, each repository's `main`, the Component Outputs, and what is merged and not applied."""

    change: dict | None
    states: dict[str, str]
    mains: dict[str, str]
    outputs: applied.Outputs
    merged: running.Merged


class Preparing:
    """One prepare: its session, record and manifest, and each repository's prepare copy.

    The record's data holds the change asked for and, as the prepare goes, what it built and
    named, so the local change can be written from it.
    """

    def __init__(
        self,
        session: Session,
        record: Record,
        manifest: Manifest,
        copies: dict[str, Path],
        previous: prepared.Prepared | None,
        read: Read,
        *,
        flag: str,
    ):
        self.session = session
        self.screen = session.screen
        self.instance = session.instance
        self.record = record
        self.manifest = manifest
        self.copies = copies
        # The local change as the last prepare left it.
        self.previous = previous
        self.read = read
        # An upgrade of its own, not edits added to the open one.
        self.upgrading = record.data["change_kind"] == UPGRADE and flag != UPDATE_OPEN
        # How it opens its pull requests: `AND_OPEN`, `UPDATE_OPEN`, or empty when it doesn't.
        self.flag = flag
        # Each repository whose checkout couldn't take the result.
        self.unshown: set[str] = set()
        # Each repository's `main`, which its branch is built on.
        self.mains: dict[str, str] = {}
        # Each repository's commits of yours to add, and whether its branch holds this upgrade.
        self.commits: dict[str, list[str]] = {}
        self.on_upgrade: dict[str, bool] = {}
        # Each repository's commits on your branch that an upgrade generated, which aren't yours.
        self.written: dict[str, list[str]] = {}
        # The commits earlier prepares here put in a pull request, and whether each merged.
        self.opened = runs.taken(session.instance.state)
        # Each repository's template commit the recorded upgrade brings it to.
        self.known = runs.known(session, read.change)
        self.merged = {url: state == "merged" for url, state in read.states.items()}
        self.log = Log(record.log_path)
        self.screen.save_to(self.log.write)
        self.repositories = tuple(item for item in manifest.order if item.key in copies)
        # Each repository whose commits of yours conflict, and the files they conflict in.
        self.conflicting: dict[str, list[str]] = {}

    @property
    def data(self) -> dict:
        return self.record.data

    @property
    def branch(self) -> str:
        return self.data["branch"]

    # The change's branch -----------------------------------------------------------------

    def build(self) -> None:
        """Build each repository's branch: `main`, for an upgrade what its upgrade and migrate
        units write, then your commits, and what the migrate units write after them."""
        self.read_change()
        for repository in self.repositories:
            self.bring_up(repository.key)
        self.find()
        if self.upgrading:
            self.include()
        upgrade = self.data["change_kind"] == UPGRADE
        if upgrade:
            self.upgrade()
            self.migrate()
        for repository in self.repositories:
            self.add(repository.key)
        if not self.upgrading:
            self.show(self.conflicting)
            self.refuse_conflicts()
        if upgrade and self.data.get("added"):
            self.migrate()
        self.show_added()

    def read_change(self) -> None:
        """Read what the instance's open change says of each repository, when this prepare adds to
        it: it builds on its branch on GitHub while its pull request is open."""
        found, states = self.read.change, self.read.states
        same = self.flag == UPDATE_OPEN and found is not None
        requests = ((found or {}).get("pull_requests") or []) if same else []
        # Once part of it has merged, adding to it only opens the parts with no pull request: an
        # upgrade's from its target alone, and a Configuration Change's with your commits there.
        merged = same and "merged" in states.values()
        self.leaves = {item["repository"] for item in requests} if merged else set()
        self.adds_nothing = merged and self.data["change_kind"] == UPGRADE
        self.data["builds_on"] = [
            item["repository"]
            for item in requests
            if states.get(item["url"]) == "open" and not merged
        ]
        # What an upgrade's pull requests name, which adding to it keeps.
        kept = (found if same else None) or {}
        self.data["starts_at"] = self.data.get("starts_at") or kept.get("start")
        self.data["kept_notes"] = list(kept.get("notes") or [])

    def builds_on(self, repository: str) -> str | None:
        """GitHub's branch, which the repository's branch starts from while its pull request is
        open; None when it starts from `main`."""
        on_github = self.data["leases"][repository] and repository in self.data["builds_on"]
        return f"refs/remotes/origin/{self.branch}" if on_github else None

    def bring_up(self, repository: str) -> None:
        """Put the repository's copy on the change's branch at what it starts from, and bring
        your checkout's commits into the copy.

        GitHub's branch as fetched here is the lease its push holds.
        """
        mapped = self.instance.components[repository]
        copy = self.copies[repository]
        main = places.main_of(self.instance, mapped, places.PREPARE)
        self.mains[repository] = main
        held = gitops.branches({repository: copy}, self.branch)
        self.data.setdefault("leases", {})[repository] = held.get(repository, "")
        start = self.builds_on(repository)
        gitops.git("checkout", "--quiet", "--force", "-B", self.branch, start or main, cwd=copy)
        gitops.git("clean", "--quiet", "-fd", cwd=copy)
        if start is not None:
            self.replay_onto_main(repository, copy)
        self.bring_source(repository, mapped, copy)
        self.record.save()

    def find(self) -> None:
        """Find each repository's commits of yours, and stop on a branch of an upgrade that is
        neither this one nor `main`'s."""
        dropped: dict[str, list[str]] = {}
        for repository in (item.key for item in self.repositories):
            copy, source = self.copies[repository], self.data["sources"][repository]
            written = generated.read(copy, gitops.commits(copy, "HEAD", source))
            target, recorded = self.target(repository), self.recorded(repository)
            # What `main` records already was generated by an earlier upgrade, not this one.
            of_target = [
                key
                for key, item in written.items()
                if target != recorded and target in item.templates
            ]
            # Where the upgrade changes no template, its own branch is all that tells.
            own = self.data["branches"][repository] == self.branch and target == recorded
            self.on_upgrade[repository] = own or bool(of_target)
            ahead = gitops.unmerged(copy, "HEAD", source)
            if on_github := self.builds_on(repository):
                # What a rebase of GitHub's branch held before `main` moved is held too.
                fetched = set(gitops.unmerged(copy, on_github, source))
                ahead = [item for item in ahead if item in fetched]
            yours = generated.yours(copy, ahead, self.mains[repository], source)
            known = {target, recorded, self.known.get(repository)}
            if any(
                key in ahead and not set(item.templates) <= known for key, item in written.items()
            ):
                dropped[repository] = yours
                continue
            merged = [item for item in yours if self.merged_already(repository, item)]
            taken = [
                item for item in yours if item not in merged and not self.in_open(repository, item)
            ]
            held = self.adds_nothing or repository in self.leaves
            self.commits[repository] = [] if held else taken
            self.named("not_added", repository, taken if held else [])
            self.named(
                "already_merged", repository, [item for item in merged if item not in written]
            )
            self.written[repository] = [item for item in of_target if item not in yours]
        if dropped:
            raise self.on_dropped(dropped)

    def target(self, repository: str) -> str | None:
        """The template commit an upgrade brings the repository to."""
        upgrade = self.data["change_kind"] == UPGRADE
        return self.manifest.sources[repository] if upgrade else None

    def recorded(self, repository: str) -> str | None:
        """The template commit the repository's `main` records."""
        found = SourceRecord.read(self.copies[repository], self.mains[repository])
        return found.commit if found is not None else None

    def on_dropped(self, dropped: dict[str, list[str]]) -> Stop:
        """The stop for checkouts on a branch of an upgrade that is neither this one nor `main`'s,
        naming your commits on each."""
        lines = [
            f"{key} is on a branch of an upgrade main isn't on. Run git switch main."
            for key in dropped
        ]
        rows = [
            (key, _commit_said(item))
            for key, commits in dropped.items()
            for item in self.said(self.copies[key], commits)
        ]
        if rows:
            lines += ["", "Your commits on it:", *(line.plain for line in grouped(rows))]
        return Stop(
            "failed",
            "\n".join(lines),
            reason="dropped-upgrade",
            dropped={key: self.said(self.copies[key], commits) for key, commits in dropped.items()},
        )

    def include(self) -> None:
        """Ask once whether the upgrade includes your commits on branches that don't hold it;
        without a terminal they are left out."""
        asked = {
            key: commits
            for key, commits in self.commits.items()
            if commits and not self.on_upgrade[key]
        }
        if not asked:
            return
        if self.session.interactive:
            rows = [
                (self.labelled(key), _commit_said(item))
                for key, commits in asked.items()
                for item in self.said(self.copies[key], commits)
            ]
            self.screen.section("Not on main:", grouped(rows))
            answer = self.screen.choose(
                [("y", "include them"), ("n", "leave them out")],
                "Include these commits in the upgrade?",
            )
            if answer == "y":
                return
        for key, commits in asked.items():
            self.commits[key] = []
            self.named("not_included", key, commits)

    def labelled(self, repository: str) -> str:
        """A repository with the branch its checkout is on."""
        branch = self.data["branches"][repository]
        return f"{repository}, branch {branch}" if branch else repository

    def named(self, name: str, repository: str, commits: list[str]) -> None:
        """Keep commits the ending names, with their subjects."""
        if commits:
            found = self.said(self.copies[repository], commits)
            self.data.setdefault(name, {})[repository] = found

    def add(self, repository: str) -> None:
        """Add your commits to the repository's branch, and note what left it."""
        copy, source = self.copies[repository], self.data["sources"][repository]
        became = self.take_commits(repository, copy, self.commits[repository])
        self.named("added", repository, list(became))
        self.authors(repository, (self.data.get("added") or {}).get(repository, []))
        committed = (self.data.get("committed") or {}).get(repository)
        if committed:
            # Your branch's generated commits are this run's, which its pull request takes.
            became.update(dict.fromkeys(self.written[repository], committed[-1]["commit"]))
        if became:
            self.data.setdefault("became", {})[repository] = became
        lost = self.no_longer(repository, copy, source)
        if lost:
            self.data.setdefault("no_longer", {})[repository] = lost
        merges = gitops.only_in_merges(copy, self.mains[repository], source, "HEAD")
        if merges:
            files = list(dict.fromkeys(file for _, file in merges))
            self.data.setdefault("only_in_merge", {})[repository] = files
        self.record.save()

    def authors(self, repository: str, items: list[dict[str, str]]) -> None:
        """Name the author of each commit someone else made, as one a rebase onto an open change
        brought onto your branch."""
        checkout, copy = self.instance.components[repository].path, self.copies[repository]
        you = gitops.git("var", "GIT_AUTHOR_IDENT", cwd=checkout, check=False)
        email = you.stdout.partition("<")[2].partition(">")[0]
        for item in items if you.ok else ():
            found = gitops.git("log", "-1", "--format=%ae%n%an", item["commit"], cwd=copy)
            theirs, _, name = found.stdout.strip().partition("\n")
            if theirs != email:
                item["by"] = name

    def show_added(self) -> None:
        """Write an event for the commits of your branch this prepare added to the change, by
        repository; the ending lists them."""
        for repository, commits in (self.data.get("added") or {}).items():
            self.screen.emit(
                {
                    "event": "commits",
                    "run": self.record.id,
                    "repository": repository,
                    "added": commits,
                }
            )

    def replay_onto_main(self, repository: str, copy: Path) -> None:
        """Rebase GitHub's branch onto `main`, keeping every commit added to it; a merge with
        changes of its own, which a rebase drops, stops."""
        # Git's rebase leaves out a commit whose patch, all but its whitespace, `main` has.
        found = gitops.git(
            "rebase",
            "--quiet",
            "--reapply-cherry-picks",
            "-X",
            "no-renames",
            self.mains[repository],
            cwd=copy,
            check=False,
        )
        if found.ok:
            self.refuse_merges(repository, copy)
            return
        files = self.conflicts(copy)
        gitops.git("rebase", "--abort", cwd=copy, check=False)
        named = ", ".join(files) if files else f"no file conflicted ({found.first_error_line()})"
        raise Stop(
            "failed",
            f"{repository} conflicts rebasing origin/{self.branch} onto origin/main: {named}. Nothing was "
            f"pushed. Rebase origin/{self.branch} onto origin/main with `git rebase --reapply-cherry-picks`, "
            f"resolve its conflicts and push it, then run `{self.data['command']}` again.",
            reason="conflict",
            conflicts=[{"repository": repository, "files": files}],
        )

    def refuse_merges(self, repository: str, copy: Path) -> None:
        """Stop when the rebase dropped what a merge on GitHub's branch changed itself."""
        on_github = f"refs/remotes/origin/{self.branch}"
        lost = gitops.only_in_merges(copy, self.mains[repository], on_github, "HEAD")
        if not lost:
            return
        listed = "\n".join(
            f"- {merge[:12]} by "
            f"{gitops.git('log', '-1', '--format=%an', merge, cwd=copy).stdout.strip()}: {file}"
            for merge, file in lost
        )
        raise Stop(
            "failed",
            f"{repository}'s {self.branch} on GitHub has a merge with changes of its own, which rebasing "
            f"it onto main loses:\n{listed}\n\nNothing was pushed. Rebase origin/{self.branch} onto "
            "origin/main with those files in a commit of their own and push it, then run "
            f"`{self.data['command']}` again.",
            reason="merge",
            merges=[
                {"repository": repository, "commit": merge, "file": file} for merge, file in lost
            ],
        )

    def bring_source(self, repository: str, mapped: Mapped, copy: Path) -> None:
        """Bring the commit and branch of your checkout into the copy, with your edits committed
        if you say so."""
        self.take_edits(repository, mapped)
        self.data.setdefault("sources", {})[repository] = gitops.head(mapped.path)
        self.data.setdefault("branches", {})[repository] = gitops.branch(mapped.path)
        gitops.git(
            "fetch", "--quiet", str(mapped.path), "+HEAD:refs/dp-instance/checkout", cwd=copy
        )

    def merged_already(self, repository: str, commit: str) -> bool:
        """Whether an earlier prepare here added the commit to a pull request that merged, so it
        isn't taken again once `main` undid it. GitHub is asked of each pull request once."""
        root = self.instance.root
        for url in self.opened.get(repository, {}).get(commit, []):
            if url not in self.merged:
                github.check_signed_in(root, [url])
                self.merged[url] = github.merged(root, url)
            if self.merged[url]:
                return True
        return False

    def in_open(self, repository: str, commit: str) -> bool:
        """Whether a run here added the commit to a pull request of the open change that is still
        open, while this one adds to that change, which holds it however it was rebased."""
        urls = self.opened.get(repository, {}).get(commit, set())
        return self.flag == UPDATE_OPEN and any(self.read.states.get(url) == "open" for url in urls)

    @staticmethod
    def said(copy: Path, commits: list[str]) -> list[dict[str, str]]:
        """Each commit with its subject."""
        return [
            {
                "commit": commit,
                "subject": gitops.git("log", "-1", "--format=%s", commit, cwd=copy).stdout.strip(),
            }
            for commit in commits
        ]

    def take_commits(self, repository: str, copy: Path, commits: list[str]) -> dict[str, str]:
        """Add your commits to the change's branch, in order; each one added, with the commit it
        became. One that comes out empty is dropped, and one that conflicts leaves them all out."""
        taken: dict[str, str] = {}
        tip = gitops.head(copy)
        for commit in commits:
            # A commit whose file moved conflicts, so it is never put in the new file by a guess.
            found = gitops.git("cherry-pick", "-X", "no-renames", commit, cwd=copy, check=False)
            if found.ok:
                taken[commit] = gitops.head(copy)
                continue
            files = self.conflicts(copy)
            picking = gitops.git(
                "rev-parse", "--verify", "--quiet", "CHERRY_PICK_HEAD", cwd=copy, check=False
            ).ok
            empty = (
                picking
                and not files
                and gitops.git("diff", "--quiet", "HEAD", cwd=copy, check=False).ok
            )
            gitops.git("cherry-pick", "--abort", cwd=copy, check=False)
            if empty:
                continue
            if not files:
                raise failed(
                    f"Adding your commit {commit[:12]} to {repository} failed: {found.first_error_line()}. "
                    "Nothing was pushed."
                )
            gitops.git("reset", "--quiet", "--hard", tip, cwd=copy)
            self.conflicting[repository] = files
            return {}
        return taken

    def no_longer(self, repository: str, copy: Path, source: str) -> list[dict[str, str]]:
        """The commits the last prepare added that aren't on your branch, and that neither the
        change's branch nor `main` holds."""
        found = self.previous.repositories.get(repository) if self.previous is not None else None
        if found is None or not found.added:
            return []
        newest = found.added[-1]["commit"]
        opened = self.opened.get(repository, {})
        # The commits it added follow one another, so the newest tells of them all, a squash too.
        lacks = set(gitops.unmerged(copy, "HEAD", newest)) if places.has(copy, newest) else set()

        def lost(commit: str) -> bool:
            if any(self.merged.get(url) for url in opened.get(commit, [])):
                return False
            if not places.has(copy, commit):
                return True
            return not gitops.reaches(copy, source, commit) and commit in lacks

        return [item for item in found.added if lost(item["commit"])]

    def refuse_conflicts(self, *, prepared: bool = False) -> None:
        """Stop while your commits conflict in any repository; an upgrade may be ``prepared``
        without them."""
        if not self.conflicting:
            return
        # An upgrade's checkout may be switched to it, so its branch is named.
        listed = "\n".join(
            f"- {self.labelled(key) if prepared else key}" for key in self.conflicting
        )
        opening = f" {self.flag}" if self.flag else ""
        said = (
            ["The upgrade is prepared without them, and your branch isn't changed."]
            if prepared
            else []
        )
        said += ["Nothing was opened."] if opening else []
        without = f"\n{' '.join(said)}\n" if said else ""
        those = "those branches" if len(self.conflicting) > 1 else "that branch"
        where = (
            f"On {those}, run `git rebase {checkouts.CHANGE}`"
            if prepared
            else f"Run `git rebase {checkouts.CHANGE}` in each"
        )
        # A rebase makes new commits of them, which a prepare takes.
        merged = "".join(
            f"\n- {key}: {_commit_said(item)}"
            for key in self.conflicting
            for item in (self.data.get("already_merged") or {}).get(key, [])
        )
        kept = f"\n\n{MERGED} leave them out of the rebase.{merged}" if merged else ""
        raise Stop(
            "failed",
            f"Your commits conflict in:\n{listed}\n{without}\n{where}, fix the conflicts and run "
            f"`dp-instance prepare{opening}` again.{kept}",
            reason="conflict",
            conflicts=[
                {"repository": repository, "files": files}
                for repository, files in self.conflicting.items()
            ],
        )

    def take_edits(self, repository: str, mapped: Mapped) -> None:
        """Offer to commit your uncommitted edits to your branch; otherwise leave them out, which
        the ending names.

        It asks only at a terminal. An upgrade's first build doesn't ask: the edits join it
        afterwards, on the migrated files.
        """
        files = gitops.uncommitted(mapped.path, untracked=True)
        if not files:
            return
        if self.session.interactive and not self.data.get("starts_upgrade"):
            untracked = set(gitops.untracked(mapped.path))
            said = [
                f"{name} (untracked: new to Git)" if name in untracked else name for name in files
            ]
            self.screen.section("Not committed:", grouped((repository, name) for name in said))
            answer = self.screen.choose(
                [("y", "commit them"), ("n", "leave them out")],
                "Commit these edits to your branch first?",
            )
            on = gitops.branch(mapped.path)
            if answer == "y" and on in (None, "main"):
                # Never commit on `main`, which a squash merge would leave behind; the change's
                # branch is taken only once everything on it has merged.
                on = self.branch if self.reusable(repository, mapped) else None
                if on is not None:
                    gitops.git("checkout", "--quiet", "-B", on, cwd=mapped.path)
            if answer == "y" and on is not None:
                listed = "".join(f"{name}\0" for name in files)
                processes.run(
                    "git",
                    "add",
                    "--all",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    cwd=mapped.path,
                    input=listed,
                )
                processes.run("git", "commit", "--quiet", "--message", EDITS, cwd=mapped.path)
                self.screen.note(f"Your edits to {repository} are committed on your branch {on}.")
                return
        self.data.setdefault("left_out", {})[repository] = files

    def reusable(self, repository: str, mapped: Mapped) -> bool:
        """Whether the checkout has no branch named as the change, or one whose every commit has
        merged; it names one that hasn't."""
        mine = f"refs/heads/{self.branch}"
        copy, held = self.copies[repository], "refs/dp-instance/branch"
        found = gitops.git(
            "fetch", "--quiet", str(mapped.path), f"+{mine}:{held}", cwd=copy, check=False
        )
        merged = functools.partial(self.merged_already, repository)
        if not found.ok or not checkouts.holds_more(copy, self.mains[repository], held, merged):
            return True
        self.screen.note(
            f"{repository}'s branch {self.branch} holds commits main doesn't, so your edits are left "
            "out, not committed."
        )
        return False

    @staticmethod
    def conflicts(copy: Path) -> list[str]:
        found = gitops.git("diff", "--name-only", "--diff-filter=U", "-z", cwd=copy, check=False)
        return [name for name in found.stdout.split("\0") if name]

    # The upgrade's two operations --------------------------------------------------------

    def upgrade(self) -> None:
        """Run the engine's `upgrade`, from the target's template source, on each copy whose
        template source record isn't at the manifest's commit, and commit what it wrote."""
        upgrading = []
        for repository in self.repositories:
            found = SourceRecord.read(self.copies[repository.key])
            if found is None:
                raise failed(f"{repository.key}'s copy has no template source record.")
            if found.commit != self.manifest.sources[repository.key]:
                upgrading.append(repository)
        if not upgrading:
            return
        sources = self.fetch_sources([repository.key for repository in upgrading])
        self.copy_notes(sources)
        title = targets.title(self.manifest)
        for repository in upgrading:
            cli = Cli(
                repository.owner.command,
                self.copies[repository.key],
                self.log,
                sources[repository.key],
            )
            arguments = (
                UPGRADE,
                "--to",
                self.manifest.sources[repository.key],
                "--platform-version",
                self.manifest.platform_version,
                "--json",
            )
            with self.screen.busy(f"Upgrading {repository.key} to {title}"):
                call = cli.run(*arguments)
            self.operation(
                repository.key, repository.owner.key, UPGRADE, call, f"{UPGRADE_TO}{title}"
            )

    def migrate(self) -> None:
        """Run the `migrate` of each component the instance lists, from the copy's upgraded
        code, in the manifest's order, and commit what each wrote."""
        listed = listed_release(self.manifest, self.copies)
        for repository in (item for item in listed.order if item.key in self.copies):
            for component in repository.components:
                cli = Cli(component.command, self.copies[repository.key], self.log)
                with self.screen.busy(f"Running {component.key}'s migrate units"):
                    call = cli.run(MIGRATE, "--json")
                self.operation(
                    repository.key,
                    component.key,
                    MIGRATE,
                    call,
                    f"Run {component.key}'s migrate units",
                )

    def operation(
        self, repository: str, component: str, name: str, call: Call, message: str
    ) -> None:
        """Commit what an upgrade or a migrate wrote, and note each file of yours it restored or
        removed, which the ending names.

        One that ended in error stops the prepare, with nothing of it committed.
        """
        events = call.finished(name)
        event = events[-1] if events else {}
        written = [str(item) for item in event.get("files_written") or []]
        removed = [str(item) for item in event.get("removed") or []]
        restored = [str(item) for item in event.get("restored") or []]
        if call.status == ERROR or event.get("status") == ERROR or not events:
            said = call.message if call.status == ERROR else event.get("message") or call.message
            wrote = (
                f" It wrote {', '.join([*written, *removed])} first;" if written or removed else ""
            )
            raise Stop(
                "failed",
                f"{component}'s {name} ended in error: {str(said).rstrip('.')}.{wrote} nothing of it is "
                "committed, and the local change is as it was.",
                reason="transient" if call.temporary else name,
                operation={
                    "repository": repository,
                    "component": component,
                    "files_written": written,
                },
            )
        left_out = ignored(
            self.copies[repository], [path for path in written if path not in removed]
        )
        if left_out:
            raise Stop(
                "failed",
                f"{component}'s {name} wrote {', '.join(left_out)}, which {repository} ignores, so no "
                "commit can take it; nothing of it is committed, and the local change is as it "
                "was.",
                reason="ignored",
                ignored={"repository": repository, "component": component, "files": left_out},
            )
        for key, found in (("restored", restored), ("removed", removed)):
            if found:
                self.data.setdefault(key, {}).setdefault(repository, []).extend(found)
        if restored or removed:
            self.screen.emit(
                {
                    "event": "files",
                    "run": self.record.id,
                    "repository": repository,
                    "component": component,
                    "operation": name,
                    "restored": restored,
                    "removed": removed,
                }
            )
        commit = commit_files(
            self.copies[repository],
            [*written, *removed],
            message,
            self.manifest.sources[repository],
        )
        if commit is not None:
            self.data.setdefault("committed", {}).setdefault(repository, []).append(
                {"commit": commit, "subject": message}
            )
        self.record.save()

    def fetch_sources(self, keys: list[str]) -> dict[str, Path]:
        """Each repository's template source at the target, fetched together into
        `.dp-instance/src/`."""
        channel = self.data.get("channel")
        releases = self.session.releases
        template_sources.check_development_keys(
            self.instance, releases, self.manifest, channel, keys
        )
        folders = {key: self.instance.own(places.SOURCE, key) for key in keys}

        def fetch_one(key: str) -> bool:
            development = template_sources.from_development(releases, self.manifest, channel, key)
            return template_sources.fetch(
                folders[key], self.copies[key], self.manifest.sources[key], development, key
            )

        with self.screen.busy(
            f"Fetching the target source of {_count(len(keys), 'repository', 'repositories')}"
        ):
            template_sources.fetch_all(keys, fetch_one)
        return folders

    def copy_notes(self, sources: dict[str, Path]) -> None:
        """Copy the release notes of each template the upgrade moves into the run's
        `notes/<template>/`, and name each."""
        copied = template_sources.copy_notes(
            self.session.releases,
            self.manifest.platform_version,
            self.data.get("start"),
            sources,
            lambda repository, version: self.record.file("notes", repository, f"{version}.md"),
        )
        self.data["notes"] = [self.session.relative(path) for path in copied]
        self.data["kept_notes"] = list(
            dict.fromkeys([*self.data["kept_notes"], *(path.stem for path in copied)])
        )
        if copied:
            self.screen.blank()
        for path in copied:
            self.screen.labelled("Release notes:", self.session.relative(path))

    # Its end -----------------------------------------------------------------------------

    def ahead(self, repository: str) -> int:
        """How many commits the repository's branch holds that `main` hasn't."""
        found = gitops.git(
            "rev-list",
            "--count",
            f"{self.mains[repository]}..{self.branch}",
            cwd=self.copies[repository],
        )
        return int(found.stdout.strip() or 0)

    def left(self) -> prepared.Prepared | None:
        """The local change as this prepare leaves it: each repository whose branch holds
        a commit `main` hasn't; None when none does."""
        repositories = {}
        for repository in self.repositories:
            key = repository.key
            if not self.ahead(key) or key in self.leaves:
                continue
            repositories[key] = prepared.Repository(
                gitops.head(self.copies[key]),
                self.data["leases"][key],
                tuple((self.data.get("added") or {}).get(key, [])),
                tuple((self.data.get("left_out") or {}).get(key, [])),
                tuple(dict.fromkeys((self.data.get("restored") or {}).get(key, []))),
                tuple(dict.fromkeys((self.data.get("removed") or {}).get(key, []))),
            )
        if not repositories:
            return None
        canary = self.data.get("channel") == "canary"
        return prepared.Prepared(
            self.data["change_kind"],
            self.data.get("change_target"),
            self.branch,
            self.data["title"],
            repositories,
            self.manifest.text if canary else None,
            self.record.id,
            self.session.operator["who"],
            now(),
            targets.candidate_name(self.manifest) if canary else None,
            self.data["starts_at"],
            tuple(self.data["kept_notes"]),
        )

    def from_main(self, repository: str) -> list[dict[str, str]]:
        """The commits of `main` your branch hasn't."""
        copy, source = self.copies[repository], self.data["sources"][repository]
        return [
            {"commit": commit, "subject": subject}
            for commit, subject in gitops.first_parents(copy, source, self.mains[repository])
        ]

    def show_prepared(self, files: dict[str, dict[str, int]]) -> None:
        """List what came from `main` and from your checkouts, what is no longer in the change,
        your edits left out, restored over or removed, then, for each repository, the commits this
        prepare wrote itself and how many files the change adds, changes and removes."""
        rows: dict[str, list[tuple[str, str]]] = {title: [] for title in HEADINGS}
        for key in (item.key for item in self.repositories):
            found = {kind: (self.data.get(kind) or {}).get(key, []) for kind in NAMED}
            yours = self.labelled(key)
            rows[NOT_ADDED] += [(key, _commit_said(item)) for item in found["not_added"]]
            if key in self.leaves:
                # What an add built where it leaves the pull request as it is isn't in the change.
                continue
            rows[FROM_MAIN] += [(key, _commit_said(item)) for item in found["from_main"]]
            rows[FROM_CHECKOUTS] += [(yours, _commit_said(item)) for item in found["added"]]
            rows[NO_LONGER] += [(key, _commit_said(item)) for item in found["no_longer"]]
            rows[MERGED] += [(key, _commit_said(item)) for item in found["already_merged"]]
            rows[NOT_INCLUDED] += [(yours, _commit_said(item)) for item in found["not_included"]]
            rows[LEFT_OUT] += [(key, path) for path in found["left_out"]]
            rows[ONLY_IN_MERGE] += [(key, path) for path in found["only_in_merge"]]
            for path in dict.fromkeys(found["restored"]):
                rows[REMOVED if path in found["removed"] else RESTORED].append((key, path))
            rows[PREPARED] += [(key, _commit_said(item)) for item in found["committed"]]
            if key in files:
                rows[PREPARED].append((key, gitops.counts_said(files[key])))
        for title, listed in rows.items():
            more = [Text(TAKE_AGAIN)] if title == MERGED and listed else []
            self.screen.section(title, [*grouped(listed), *more])

    def leave(self, found: prepared.Prepared | None) -> None:
        """Leave the result in each checkout it touches as `dp-instance/change`, or what your
        commits conflict with, and in no other."""
        touched = {*(found.repositories if found is not None else ()), *self.conflicting}
        self.show(touched)
        for key, mapped in self.instance.components.items():
            if key not in touched:
                self.refused(key, checkouts.clear(mapped.path))

    def show(self, repositories: Collection[str]) -> None:
        """Leave each repository's branch in its checkout as `dp-instance/change`."""
        for key, mapped in self.instance.components.items():
            if key in repositories:
                self.refused(key, checkouts.show(mapped.path, self.copies[key], self.branch))

    def refused(self, repository: str, said: str | None) -> None:
        """Name a checkout that couldn't take `dp-instance/change`, which stops nothing."""
        if said is not None:
            self.unshown.add(repository)
            self.screen.blank()
            self.screen.note(f"{repository} couldn't take {checkouts.CHANGE}: {said.rstrip('.')}.")

    def offer_switch(self, found: prepared.Prepared) -> None:
        """Ask whether to switch the checkouts to the change, and name those left as they are."""
        ready: list[str] = []
        left: list[str] = []
        for key in found.repositories:
            checkout = self.instance.components[key].path
            if key in self.unshown or not checkouts.differs(checkout):
                continue
            edited = key in (self.data.get("left_out") or {})
            merged = functools.partial(self.merged_already, key)
            why = checkouts.why_left(checkout, key, self.branch, edited, merged)
            if why is None:
                ready.append(key)
            else:
                left.append(checkouts.left(why))
        if ready:
            listed = "\n".join(f"- {key}" for key in ready)
            answer = self.screen.choose(
                [("y", "switch"), ("n", "leave them")],
                f"Switch these checkouts to {self.branch}, to look at the files?\n{listed}",
            )
            for key in ready if answer == "y" else ():
                said = checkouts.switch(self.instance.components[key].path, self.branch)
                if said is not None:
                    left.append(checkouts.left(f"{key} is left as it is: {said.rstrip('.')}."))
        for text in left:
            self.screen.blank()
            self.screen.note(text)

    def end(self, replacing: prepared.Prepared | None, discards: bool) -> Result:
        """Write the local change in place of ``replacing``, then open its pull requests
        or say what it prepared.

        With nothing ahead of `main`, nothing is written, and ``discards`` removes the old record.
        """
        found = self.left()
        files = prepared.files(self.instance, found, self.mains) if found is not None else {}
        self.data["from_main"] = {key: item for key in files if (item := self.from_main(key))}
        detail = {
            "run": self.record.id,
            "branch": self.branch,
            **{name: self.data.get(name) or {} for name in NAMED if name != "committed"},
            "files": files,
            "notes": self.data.get("notes") or [],
            **self.read.merged.describe(),
        }
        self.show_prepared(files)
        if replacing is not None and (found is not None or discards):
            self.screen.blank()
            self.screen.note(
                f"Replaces the local change prepared at {replacing.at or 'an earlier run'}, "
                f"{replacing.title}, which had no pull requests."
            )
            detail["replaced"] = replacing.title
        held = self.data.get("not_added") or {}
        if found is None:
            self.leave(None)
            self.refuse_conflicts()
            # Adding to the open change ends the local change only once it opens.
            if discards and self.flag != UPDATE_OPEN:
                prepared.remove(self.instance)
            if held:
                message = "Nothing opened: part of the change has merged."
                self.record.complete(CHANGES, message)
                self.screen.ending(CHANGES, message)
                return Result("prepare", CHANGES, message, detail, self.not_added(held))
            message = (
                "Nothing to prepare: no repository's branch holds a commit origin/main hasn't."
            )
            self.record.complete(NO_CHANGES, message)
            self.screen.ending(NO_CHANGES, message)
            return Result("prepare", NO_CHANGES, message, detail)
        # Adding to the open change leaves your local change as it was, until it ends it.
        for key, commit in found.commits.items() if self.flag != UPDATE_OPEN else ():
            # A stopped prepare moves the branch, and the local change stays as it was.
            gitops.git("update-ref", prepared.KEPT, commit, cwd=self.copies[key])
        if self.flag != UPDATE_OPEN:
            prepared.write(self.instance, found)
        self.data["prepared"] = found.describe()["repositories"]
        self.record.save()
        self.leave(found)
        # Nothing is switched to an add you then decline.
        added = self.adds() if self.flag == UPDATE_OPEN else None
        if added is not None:
            raise Stop("decision", added[0], reason=added[1])
        if self.session.interactive:
            self.offer_switch(found)
        # An upgrade is written without the commits that conflict with it, and isn't opened so.
        self.refuse_conflicts(prepared=True)
        stays = self.stays_local() if self.flag == AND_OPEN else None
        if self.flag and stays is None:
            read = replace(self.read, mains={**self.read.mains, **self.mains})
            opening = Opening(
                self.session,
                self.record,
                found,
                self.copies,
                read,
                self.merged_already,
                updating=self.flag == UPDATE_OPEN,
            )
            # An add ends the local change of the change it adds to, unless it left commits out.
            ends = self.flag == UPDATE_OPEN and discards and not held
            return opening.open(detail, ends, self.not_added(held))
        count = _count(len(found.repositories), "repository", "repositories")
        message, reason = stays or (f"Prepared the local change: {count}, on {self.branch}.", "")
        left = tuple(
            Left(
                None,
                CHANGE,
                f"{key}: {_count(self.ahead(key), 'commit', 'commits')} on {self.branch}",
            )
            for key in found.repositories
        )
        self.record.complete(CHANGES, message)
        self.screen.ending(CHANGES, message)
        because = {"reason": reason} if reason else {}
        return Result(
            "prepare",
            CHANGES,
            message,
            {**detail, "prepared": self.data["prepared"], **because},
            left,
        )

    def not_added(self, held: dict[str, list[dict]]) -> tuple[Left, ...]:
        """What an add left in your checkouts because part of the change has merged."""
        return tuple(
            Left(None, CHANGE, f"{key}: {_count(len(items), 'commit', 'commits')} not added")
            for key, items in held.items()
        )

    def adds(self) -> tuple[str, str] | None:
        """Why you don't add to another operator's open change, with its reason; None when you do,
        as you do to your own without being asked."""
        change = self.read.change or {}
        by, mine = runs.author(self.instance.root, change)
        if mine or self.session.options.auto_approve:
            return None
        said = (
            f"Open now, by {by}: {change['title']}\nAdding to it means each of its pull requests "
            "needs approving again."
        )
        if not self.session.interactive:
            return (
                f"{said}\n\n`{self.data['command']} --auto-approve` adds to it.",
                "not-yours",
            )
        self.screen.blank()
        self.screen.note(said)
        answer = self.screen.choose([("y", "add"), ("n", "stop")], "Add to it?")
        return None if answer == "y" else ("Not added; nothing was pushed.", "not-added")

    def stays_local(self) -> tuple[str, str] | None:
        """Why the local change isn't opened, with its reason: another change is open, or `main`
        holds merged work no apply has applied and nobody said to open beside it. None when it
        opens."""
        change, states = self.read.change, self.read.states
        if change is not None and "open" in states.values():
            urls = [
                item["url"] for item in change["pull_requests"] if states[item["url"]] == "open"
            ]
            by, _ = runs.author(self.instance.root, change)
            listed = "".join(f"\n- {url}" for url in urls)
            return (
                f"Open now, by {by}:\n{change['title']}{listed}\n\nAn instance has one open change "
                "at a time, so yours stays local.\nOpen it once that one is applied, add to it with "
                f"`dp-instance prepare {UPDATE_OPEN}`, or close its pull requests in GitHub to go "
                "first.",
                "open-change",
            )
        merged = self.read.merged.lines()
        if not merged or self.session.options.auto_approve:
            return None
        if not self.session.interactive:
            return (
                "Not opened: main holds merged work that isn't applied yet, and the next apply "
                f"applies both together. `{self.data['command']} --auto-approve` opens this too.",
                "merged-not-applied",
            )
        self.screen.section(running.MERGED, merged)
        answer = self.screen.choose(
            [("y", "open"), ("n", "stop")], "The next apply applies both together. Open this too?"
        )
        return None if answer == "y" else ("Not opened; the local change stays.", "not-opened")


def planned_report(instance: Instance, trees: dict[str, str], read: Read) -> str | None:
    """The report of the newest whole plan here, when a plan of ``trees``, each repository's
    content of the change, would plan the same now; None otherwise.

    It would not once another repository is in or out of the change, a repository's `main` moved,
    or the platform changed: a component's applied commit, or when its outputs were published.
    """
    for run in records(instance.state, ("plan",)):
        try:
            summary = json.loads((run.folder / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(summary, dict) or summary.get("step"):
            continue
        report = summary.get("report")
        now_held = {
            "trees": summary.get("trees") == trees,
            "mains": summary.get("mains") == read.mains,
            "platform": read.outputs.found is not None
            and summary.get("platform") == applied.state(read.outputs),
        }
        return report if isinstance(report, str) and all(now_held.values()) else None
    return None


class Opening:
    """The pull requests of the local change, pushed and opened, with the change recorded
    as the instance's open change."""

    def __init__(
        self,
        session: Session,
        record: Record,
        found: prepared.Prepared,
        copies: dict[str, Path],
        read: Read,
        merged: Callable[[str, str], bool],
        *,
        updating: bool,
    ):
        self.session = session
        self.read = read
        # Whether a merged pull request took a commit of the repository.
        self.merged = merged
        # Whether it adds to the open change, whose pull requests it keeps; a Configuration Change
        # goes on without one closed unmerged.
        self.updating = updating
        self.kept = [
            item
            for item in (read.change or {}).get("pull_requests") or []
            if updating and (found.kind == UPGRADE or read.states.get(item["url"]) != "closed")
        ]
        self.screen = session.screen
        self.instance = session.instance
        self.record = record
        self.found = found
        self.copies = copies
        # The newest plan's report, while it is still what a plan of this content would say.
        trees = {key: gitops.tree(copies[key], commit) for key, commit in found.commits.items()}
        self.report = planned_report(session.instance, trees, read)
        # The local change, which each part that opens leaves.
        self.local = found
        # Each file the upgrade put back over a hand edit, as a description names it.
        self.restored = list(
            dict.fromkeys(
                [
                    *self.restored_before(),
                    *(
                        f"- {key}: {span(path)}"
                        f"{', which the template dropped' if path in item.removed else ''}"
                        for key, item in found.repositories.items()
                        for path in item.restored
                    ),
                ]
            )
        )

    def restored_before(self) -> list[str]:
        """The files the open upgrade's descriptions already name as restored, which a build on
        GitHub's branches doesn't restore again."""
        change = self.read.change or {}
        if self.found.kind != UPGRADE or change.get("branch") != self.found.branch:
            return []
        link = next((url for url, state in self.read.states.items() if state == "open"), None)
        if link is None:
            return []
        return said_restored(github.pull_request(self.instance.root, link)["body"])

    def push(self, repository: str, copy: Path, commit: str, lease: str) -> None:
        """Push the prepared commit to the change's branch on GitHub, only while that branch is
        at ``lease``.

        ``lease`` is the commit fetched when the change was built or last pushed, empty when
        GitHub had no branch, so a push never overwrites what someone else pushed meanwhile. Git
        does nothing when GitHub already holds the commit.
        """
        branch = self.found.branch
        url = gitops.origin(copy)
        # An explicit push URL, because Git applies no `pushInsteadOf` rule to one.
        found = gitops.remote_git(
            "-c",
            f"remote.origin.pushurl={url}",
            "push",
            "--quiet",
            f"--force-with-lease=refs/heads/{branch}:{lease}",
            "origin",
            f"{commit}:refs/heads/{branch}",
            cwd=copy,
            answer=lambda found: LEASE_REJECTED.search(found.stderr) is not None,
        )
        if found.ok:
            return
        raise Stop(
            "failed",
            f"{repository}'s {branch} on GitHub changed after this change was prepared, as when someone "
            "pushed to it, so nothing was pushed to it and its pull request is as it was.",
            reason="lease",
        )

    def refuse_held(self) -> None:
        """Stop before any push while GitHub's branch of the change holds a commit that neither
        `main` nor this change does, such as another change's or one pushed under its name; one
        a merged pull request took is `main`'s."""
        found: dict[str, list[str]] = {}
        for key, item in self.found.repositories.items():
            copy = self.copies[key]
            if not item.lease:
                continue
            missing = gitops.unmerged(copy, item.commit, item.lease)
            merges = gitops.only_in_merges(copy, item.commit, item.lease, item.commit)
            if held := [*(c for c in missing if not self.merged(key, c)), *dict(merges)]:
                found[key] = held
        if not found:
            return
        rows = [
            (key, gitops.git(*AUTHORED, commit, cwd=self.copies[key]).stdout.strip())
            for key, commits in found.items()
            for commit in commits
        ]
        listed = "\n".join(line.plain for line in grouped(rows))
        raise Stop(
            "failed",
            f"GitHub's {self.found.branch} holds commits this change doesn't:\n{listed}\n\nNothing "
            f"was pushed. Delete the branch in GitHub, then run `{self.record.data['command']}` again.",
            reason="branch-held",
            held=found,
        )

    def open(self, detail: dict, ends_local: bool, kept: tuple[Left, ...]) -> Result:
        """Push and open, or describe again, each part; an add ends the local change when
        ``ends_local``, and ``kept`` is what it left there."""
        self.refuse_held()
        self.refuse_other()
        self.record.data.setdefault("requests", {})
        # Each pull request's description as it was last written, and those opened and moved.
        written: dict[str, str] = {}
        opened_now, moved = 0, 0
        for key, taken in self.found.repositories.items():
            copy = self.copies[key]
            self.push(key, copy, taken.commit, taken.lease)
            url = gitops.origin(copy) or ""
            already = github.open_for(copy, url, self.found.branch)
            opened = already
            if opened is None:
                opened_now += 1
                written[key] = self.body(key)
                opened = github.create(copy, url, self.found.branch, self.found.title, written[key])
            self.record.data["requests"][key] = {**opened, "pushed": taken.commit}
            self.record.save()
            self.record_open_change()
            if not self.updating:
                self.leaves(key)
            if already is not None:
                # An open pull request is updated only when its branch moved.
                moved += taken.lease != taken.commit
                written[key] = self.body(key)
                github.describe(copy, url, opened["number"], self.found.title, written[key])
            if len(self.record.data["requests"]) == 1:
                self.screen.blank()
                self.screen.print(Text("Pull requests:", style=LABEL))
            self.screen.print(Text.assemble("- ", link(opened["url"], opened["url"])))
            self.screen.emit(
                {"event": "pull_request", "run": self.record.id, "repository": key, **opened}
            )
        if ends_local:
            # Its commits are in the open change now.
            prepared.remove(self.instance)
        requests = self.requests()
        undescribed = self.describe(written)
        counts = [
            f"{said}: {_count(number, 'pull request', 'pull requests')}"
            for said, number in (
                ("Opened", opened_now),
                ("updated" if opened_now else "Updated", moved),
            )
            if number
        ]
        message = (
            f"{', '.join(counts)} to review in GitHub. {TOGETHER}"
            if counts
            else "Nothing new to add: the open change already holds all of this."
        )
        # A pull request is left to merge, whether or not this prepare wrote a commit.
        self.record.complete(CHANGES, message)
        self.screen.section(
            "Not described:",
            grouped((item["url"], item["message"]) for item in undescribed),
            "bold orange1",
        )
        self.screen.ending(CHANGES, message)
        return Result(
            "prepare",
            CHANGES,
            message,
            {
                **detail,
                "pull_requests": requests,
                **({"undescribed": undescribed} if undescribed else {}),
            },
            (
                *(
                    Left(None, CHANGE, f"{item['repository']}: {item['url']} to merge")
                    for item in requests
                ),
                *kept,
            ),
        )

    def requests(self) -> list[dict]:
        return [
            {"repository": key, **found}
            for key, found in (self.record.data.get("requests") or {}).items()
        ]

    def describe(self, written: dict[str, str]) -> list[dict]:
        """Describe again each pull request whose description ``written`` lacks a pull request
        opened after it, such as its own; those that couldn't be, with why.

        Each already has a description of its commits, so a failure here is only noted.
        """
        undescribed = []
        for item in self.requests():
            key, copy = item["repository"], self.copies[item["repository"]]
            body = self.body(key)
            if body == written[key]:
                continue
            try:
                github.describe(
                    copy, gitops.origin(copy) or "", item["number"], self.found.title, body
                )
            except Stop as stop:
                undescribed.append({"url": item["url"], "message": stop.message})
        return undescribed

    def leaves(self, repository: str) -> None:
        """Take a repository whose pull request opened out of the local change."""
        rest = {key: item for key, item in self.local.repositories.items() if key != repository}
        self.local = replace(self.local, repositories=rest)
        if rest:
            prepared.write(self.instance, self.local)
        else:
            prepared.remove(self.instance)

    def refuse_other(self) -> None:
        """Stop while the recorded change is another one with a pull request still open, which is
        never replaced."""
        found = self.session.connect().change()
        if found is not None and found.get("branch") != self.found.branch:
            still = [
                item
                for item in found.get("pull_requests") or []
                if github.state(self.instance.root, item["url"]) == "open"
            ]
            if still:
                raise Stop(
                    "failed",
                    f"The instance's open change, {found.get('title')}, has open pull requests, so this "
                    "change isn't recorded in its place: "
                    + "; ".join(f"{item['repository']}'s {item['url']}" for item in still)
                    + ". Merge or close them first, then prepare again.",
                    reason="open-change",
                )

    def record_open_change(self) -> None:
        """Record the change as the instance's open change, the only one, with each pull request
        opened so far."""
        self.refuse_other()
        data = self.record.data
        self.session.connect().record_change(
            {
                "kind": self.found.kind,
                "change": data.get("change"),
                "branch": self.found.branch,
                "title": self.found.title,
                "target": self.found.target,
                "channel": data.get("channel"),
                "start": self.found.start,
                "notes": list(self.found.notes),
                "run": self.record.id,
                "pull_requests": self.pull_requests(),
                **({"manifest": self.found.manifest} if self.found.manifest else {}),
                **({"candidate": self.found.candidate} if self.found.candidate else {}),
            }
        )

    def pull_requests(self) -> list[dict]:
        """The change's pull requests: this run's, and those it keeps that it opened none for."""
        mine = self.requests()
        named = {item["repository"] for item in mine}
        return [*mine, *(item for item in self.kept if item.get("repository") not in named)]

    def body(self, repository: str) -> str:
        """A pull request's description: the change's own, the same in each of its pull requests
        but for the one it marks."""
        own = (self.record.data["requests"].get(repository) or {}).get("url")
        urls = [item["url"] for item in self.pull_requests()]
        rest = []
        if urls:
            rest.append(f"Pull requests of this change. {TOGETHER.rstrip('.')}:")
            rest += [f"- {url}{' (this one)' if url == own else ''}" for url in urls]
            rest.append("")
        rest += [
            "This pull request holds only this repository's part of the change. Review its files and "
            "merge it.",
        ]
        upgrade = self.found.kind == UPGRADE
        return composed(
            self.versions() if upgrade else ["Commits of this Configuration Change:", ""],
            [] if upgrade else self.commits(),
            rest,
            self.restored,
            self.report,
            self.read.merged,
        )

    def versions(self) -> list[str]:
        """An upgrade's versions and release notes."""
        found = self.found
        target = found.title.removeprefix(UPGRADE_TO)
        version, _, candidate = target.partition(", ")
        if found.start is None:
            versions = f"to {target}"
        elif candidate and found.start.partition(", ")[0] == version:
            versions = f"from {found.start} to {candidate}"
        else:
            versions = f"from {found.start} to {target.removeprefix('Platform ')}"
        lines = [f"Upgrades {self.instance.key} {versions}."]
        if found.notes:
            notes = ", ".join(f"docs/releases/{version}.md" for version in found.notes)
            lines.append(f"Release notes: {notes}")
        return lines

    def commits(self) -> list[str]:
        """Each commit of the change that `main` hasn't, oldest first, beside its repository."""
        lines = []
        for key, item in self.found.repositories.items():
            listed = gitops.git(
                "log",
                "--reverse",
                "--no-merges",
                "--format=%h %s",
                "--abbrev=12",
                f"{self.read.mains[key]}..{item.commit}",
                cwd=self.copies[key],
            ).stdout
            for line in filter(None, listed.split("\n")):
                commit, _, subject = line.partition(" ")
                lines.append(f"- {key}  {commit}  {subject}")
        return lines
