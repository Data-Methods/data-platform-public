"""Build a change to the instance's template code in dp-instance's own copies, and open its pull
requests.

`prepare` builds in `.dp-instance/prepare/`, and `plan --to` and `plan --source` in
`.dp-instance/plan/`, from `main` as GitHub holds it; your checkout is never read. Only a
repository whose template's commit differs from the target's is built, on its branch:
`platform-<version>` for `--to`, `platform-source/<template>` for `--source`. Its build is the
engine's `upgrade`, from the target's template source, then its components' `migrate`, from the
copy's own code. Each runs in a process of its own, in the manifest's order, and neither asks or
commits anything: dp-instance commits what each wrote, one commit for the upgrade and one per
component for its migrate units (`generated`). A repository going to its template's `main` whose
configuration that template can't read, an unmerged schema raise, is put back first by reverting
the source's own commits; one whose build would change only its record's commit is left as it is.

A person commits to dp-instance's branches only values under `config/`, such as a setting a
migrate unit left `null` for the instance's value; each such commit is put back onto the new
build. Before any push, any other commit there that dp-instance didn't write stops it, and so does
a branch on GitHub that moved since it was fetched. A push
leases GitHub's branch as last fetched, so it never overwrites what someone else pushed
meanwhile, and a repository whose branch on GitHub already holds the files built isn't pushed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from rich.text import Text

from . import (
    branches,
    clock,
    generated,
    github,
    gitops,
    listing,
    places,
    processes,
    sources,
    targets,
    template_sources,
)
from .active import Held, Standing
from .components import Call, Cli, Log
from .description import TOGETHER, composed, span
from .instance import SOURCE_RECORD, enabled_components, walked
from .manifest import Manifest, notes_url
from .outcome import CHANGE, CHANGES, ERROR, NO_CHANGES, Left, Result, Stop
from .record import Record
from .screen import grouped, link
from .session import Session

# Git's answer when a push's lease no longer holds: GitHub's branch moved.
LEASE_REJECTED = re.compile(r"\[rejected\]|stale info|fetch first")
UPGRADE = "upgrade"
MIGRATE = "migrate"
RESTORED = "Restored over your edits:"
REMOVED = "Removed, your edits discarded:"
NEEDS_VALUES = "Needs your values:"
# How long `--auto-merge` waits for its pull requests to merge, reading each state this often.
MERGE_WAIT_SECONDS = 20 * 60
MERGE_POLL_SECONDS = 10


def dotted(path: Sequence[str | int]) -> str:
    """A path inside a configuration document as the engine says it: `studio.links[0].url`."""
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else f".{part}" if text else str(part)
    return text


def _null_at(document: object, path: Sequence[str | int]) -> bool:
    found = document
    for part in path:
        if isinstance(found, dict) and isinstance(part, str) and part in found:
            found = found[part]
        elif isinstance(found, list) and isinstance(part, int) and 0 <= part < len(found):
            found = found[part]
        else:
            return False
    return found is None


def say_needs(
    building: Preparing,
    needs: Sequence[dict],
    option: str,
    *,
    opened: bool,
    auto_merge: bool = False,
) -> None:
    """Name each setting needing the instance's value, and say to commit the values on the
    target's branch, then plan; nothing without one."""
    if not needs:
        return
    width = max(len(item["repository"]) for item in needs)
    files = max(len(item["file"]) for item in needs)
    building.screen.section(
        NEEDS_VALUES,
        [
            Text(
                f"  {item['repository']:<{width}}  {item['file']:<{files}}  {dotted(item['path'])}"
            )
            for item in needs
        ],
    )
    on = ", ".join(dict.fromkeys(building.branch_of(item["repository"]) for item in needs))
    plan = f"`dp-instance plan {option} --update-prs`"
    said = (
        f"Commit each value on {on} in its repository, then run {plan}."
        if opened
        else f"Run `dp-instance prepare {option} --open-prs` first, then commit each value on {on} "
        f"in its repository and run {plan}."
    )
    if auto_merge:
        said += " Auto-merge isn't on while a setting needs a value: the merge could only stop every plan."
    building.screen.note(said)


def branch_of(manifest: Manifest, repository: str) -> str:
    """The branch a target builds in a repository: its template's source branch for a source,
    else the upgrade's."""
    if repository in manifest.sources:
        return branches.source_branch(repository)
    return branches.upgrade_branch(manifest.platform_version)


def pull_title(manifest: Manifest, repository: str, ref: str | None = None) -> str:
    """A pull request's title, as its squash merge names it: `Platform upgrade to 2026.11.0`, or
    `Template source: <template> at <short commit>`, with `, from <ref>` when a branch named it."""
    if repository in manifest.sources:
        said = f"Template source: {repository} at {manifest.sources[repository][:7]}"
        return said + (f", from {ref}" if ref else "")
    return f"Platform upgrade to {targets.title(manifest).removeprefix('Platform ')}"


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def differing(
    target: Manifest,
    held: Mapping[str, Held],
    copies: Mapping[str, Path],
    *,
    upgrading: bool,
    published_as: str | None = None,
) -> list[str]:
    """The repositories to build, by template key: each whose recorded template commit differs
    from the target's, and on an upgrade each whose record names another Platform Version than
    the target's, so every record names the one Platform Version once the upgrade merges. Records
    of a candidate the target was published as hold its commits already."""
    return [
        key
        for key in sorted(copies)
        if key in target.templates
        and (
            held[key].commit != target.templates[key].commit
            or (
                upgrading
                and held[key].platform_version != target.platform_version
                and published_as != target.platform_version
            )
        )
    ]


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


class Preparing:
    """One build of a target: its session, run and manifest, each repository's copy and the
    commit it starts at, ``base``, and the repositories it builds."""

    def __init__(
        self,
        session: Session,
        record: Record,
        manifest: Manifest,
        copies: dict[str, Path],
        *,
        base: Mapping[str, str],
        held: Mapping[str, Held],
        standing: Standing,
        refs: Mapping[str, str] | None = None,
        start: str | None = None,
    ):
        self.session = session
        self.screen = session.screen
        self.instance = session.instance
        self.record = record
        self.manifest = manifest
        self.copies = copies
        self.base = dict(base)
        self.held = held
        self.start = start
        # The branch each source `--source` named was taken from.
        self.refs = dict(refs or {})
        self.log = Log(record.log_path)
        self.screen.save_to(self.log.write)
        building = differing(
            manifest,
            held,
            copies,
            upgrading=standing.at != manifest.platform_version,
            published_as=standing.published_as,
        )
        self.repositories = tuple(listing.read(key, copies[key]) for key in building)
        # Each repository's commits this build wrote, and the files of yours it restored or
        # removed, which the ending names.
        self.committed: dict[str, list[dict[str, str]]] = {}
        self.restored: dict[str, list[str]] = {}
        self.removed: dict[str, list[str]] = {}
        # The Platform Versions whose release notes this build copied.
        self.versions: list[str] = []
        # Each setting a migrate unit left `null` for the instance's value, by repository:
        # `{"file", "path"}` as the engine's `migrate` names it.
        self.needs_values: dict[str, list[dict]] = {}

    def branch_of(self, repository: str) -> str:
        return branch_of(self.manifest, repository)

    @property
    def branches(self) -> list[str]:
        """The branches this build writes, each once."""
        return list(dict.fromkeys(self.branch_of(item.key) for item in self.repositories))

    # The build -----------------------------------------------------------------------------

    def build(self) -> None:
        """Build each differing repository's branch from `main`: its upgrade, then its migrate
        units. The template sources fetched go as it ends."""
        for repository in self.repositories:
            places.checkout(
                self.copies[repository.key],
                self.base[repository.key],
                self.branch_of(repository.key),
            )
        try:
            self.upgrade()
        finally:
            places.remove_own(self.source(item.key) for item in self.repositories)
        self.migrate()
        self.leave_unchanged()

    def built(self) -> dict[str, str]:
        """Each repository's built commit, where it differs from what it started at."""
        return {
            repository.key: head
            for repository in self.repositories
            if (head := gitops.head(self.copies[repository.key])) != self.base[repository.key]
        }

    def upgrade(self) -> None:
        """Run the engine's `upgrade`, from the target's template source, on each differing
        repository, and commit what it wrote."""
        if not self.repositories:
            return
        fetched = self.fetch_sources([repository.key for repository in self.repositories])
        self.put_back(fetched)
        self.copy_notes()
        self.warn_of_engines(fetched)
        title = targets.title(self.manifest)
        for repository in self.repositories:
            cli = Cli(
                repository.owner.command,
                self.copies[repository.key],
                self.log,
                fetched[repository.key],
            )
            arguments = (
                UPGRADE,
                "--to",
                self.manifest.templates[repository.key].commit,
                "--platform-version",
                self.manifest.platform_version,
                "--json",
            )
            with self.screen.busy(f"Upgrading {repository.key} to {title}"):
                call = cli.run(*arguments)
            self.operation(
                repository.key,
                repository.owner.key,
                UPGRADE,
                call,
                pull_title(self.manifest, repository.key, self.refs.get(repository.key)),
            )

    def to_main(self, repository: str) -> bool:
        """Whether the build takes the repository's template to its Development Repository's
        `main`, by `--to main` or `--source <template>=main`."""
        return self.refs.get(repository) == targets.MAIN

    def put_back(self, fetched: Mapping[str, Path]) -> None:
        """Put back each repository going to its template's `main` whose configuration `main`'s
        template doesn't read, an unmerged schema raise, so its upgrade and migrate units build
        forward from there."""
        for repository in self.repositories:
            key = repository.key
            if not self.to_main(key):
                continue
            with self.screen.busy(f"Checking that {key}'s main template reads its configuration"):
                done = sources.put_back(
                    self.copies[key],
                    key,
                    fetched[key],
                    [component.key for component in repository.components],
                    self.manifest.templates[key].commit,
                )
            if done is not None:
                self.committed.setdefault(key, []).append(done)

    def leave_unchanged(self) -> None:
        """Leave as it is each repository going to its template's `main` whose build changes
        only its template source record's commit: `main` holds what it runs, as after its source
        merged."""
        for repository in self.repositories:
            key, copy = repository.key, self.copies[repository.key]
            if self.to_main(key) and gitops.changed_files(copy, self.base[key], "HEAD") == {
                SOURCE_RECORD.as_posix()
            }:
                places.checkout(copy, self.base[key], self.branch_of(key))
                self.committed.pop(key, None)

    def migrate(self) -> None:
        """Run the `migrate` of each component the instance lists in a differing repository,
        from the copy's upgraded code, and commit what each wrote."""
        building = {repository.key for repository in self.repositories}
        for repository in (item for item in walked(self.copies) if item.key in building):
            for component in repository.components:
                cli = Cli(
                    component.command,
                    self.copies[repository.key],
                    self.log,
                    components=enabled_components(self.copies),
                )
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

        One that ended in error stops the build, with nothing of it committed.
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
                "committed, and nothing was pushed.",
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
                "commit can take it; nothing of it is committed, and nothing was pushed.",
                reason="ignored",
                ignored={"repository": repository, "component": component, "files": left_out},
            )
        if name == MIGRATE:
            for item in event.get("needs_values") or []:
                self.needs_values.setdefault(repository, []).append(
                    {"file": str(item["file"]), "path": list(item["path"])}
                )
        for kept, found in ((self.restored, restored), (self.removed, removed)):
            if found:
                kept.setdefault(repository, []).extend(found)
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
            self.manifest.templates[repository].commit,
        )
        if commit is not None:
            self.committed.setdefault(repository, []).append({"commit": commit, "subject": message})

    def needing(self, commits: Mapping[str, str]) -> list[dict]:
        """Each setting a migrate unit left needing a value that the file still holds as `null`
        at the repository's commit in ``commits``, as a person's commit gives it a value:
        `{"repository", "file", "path"}`."""
        found = []
        for repository, items in self.needs_values.items():
            copy, commit = self.copies[repository], commits[repository]
            documents: dict[str, object] = {}
            for item in items:
                if item["file"] not in documents:
                    shown = gitops.git("show", f"{commit}:{item['file']}", cwd=copy, check=False)
                    try:
                        documents[item["file"]] = json.loads(shown.stdout) if shown.ok else None
                    except ValueError:
                        documents[item["file"]] = None
                if _null_at(documents[item["file"]], item["path"]):
                    found.append({"repository": repository, **item})
        return found

    def source(self, repository: str) -> Path:
        """The folder of this run's own the repository's template source is fetched into."""
        return places.source(self.instance, self.record.id, repository)

    def fetch_sources(self, keys: list[str]) -> dict[str, Path]:
        """Each repository's template source at the target, fetched together into folders of
        this run's own in `.dp-instance/src/`."""
        template_sources.check_development_keys(self.instance, self.manifest, keys)
        folders = {key: self.source(key) for key in keys}

        def fetch_one(key: str) -> bool:
            development = template_sources.from_development(self.manifest, key)
            commit = self.manifest.templates[key].commit
            return template_sources.fetch(folders[key], self.copies[key], commit, development, key)

        with self.screen.busy(
            f"Fetching the target source of {_count(len(keys), 'repository', 'repositories')}"
        ):
            template_sources.fetch_all(keys, fetch_one)
        return folders

    def warn_of_engines(self, sources: dict[str, Path]) -> None:
        """Say when a source `--source` named bundles another Template Engine version than the
        instance's other templates, each as this build leaves it; it refuses nothing."""
        bundled = {
            key: template_sources.engine_version(sources.get(key, copy))
            for key, copy in self.copies.items()
        }
        for key in self.manifest.sources:
            if key not in sources or bundled.get(key) is None:
                continue
            others = [
                f"{other}'s {version}"
                for other, version in bundled.items()
                if other != key and version not in (None, bundled[key])
            ]
            if others:
                self.screen.note(
                    f"{key}'s source bundles Template Engine {bundled[key]}, another version than "
                    f"{' and '.join(others)}.",
                    "orange1",
                )

    def copy_notes(self) -> None:
        """Copy the release notes of each published Platform Version the build crosses into the
        run's `notes/`, and name each."""
        copied = template_sources.copy_notes(
            self.session.releases,
            self.manifest.platform_version,
            self.start,
            lambda version: self.record.file("notes", f"{version}.md"),
        )
        self.versions = [path.stem for path in copied]
        if copied:
            self.screen.blank()
        for path in copied:
            self.screen.labelled("Release notes:", self.session.relative(path))

    # What it shows -------------------------------------------------------------------------

    def show(self, built: Mapping[str, str]) -> None:
        """Say what the build changes: which branches and how many repositories, the files of
        yours restored over or removed, then for each repository its template commits, the
        commits this build wrote and Git's summary of what its branch changes."""
        screen = self.screen
        restored: list[tuple[str, str]] = []
        removed: list[tuple[str, str]] = []
        for key in (item.key for item in self.repositories):
            gone = self.removed.get(key, [])
            for path in dict.fromkeys(self.restored.get(key, [])):
                (removed if path in gone else restored).append((key, path))
        screen.blank()
        builds = f"Builds {targets.release(self.manifest)} on {', '.join(self.branches)}"
        changes = _count(len(built), "repository changes", "repositories change")
        screen.print(
            Text(
                f"{targets.said(builds, self.manifest)}\n{changes}."
                if self.manifest.sources
                else f"{builds}: {changes}."
            )
        )
        screen.section(RESTORED, grouped(restored))
        screen.section(REMOVED, grouped(removed))
        for key, commit in built.items():
            old, new = self.held[key].commit, self.manifest.templates[key].commit
            stat = gitops.git("diff", "--stat", self.base[key], commit, cwd=self.copies[key])
            rows = [
                *(
                    f"{item['commit'][:12]} {item['subject']}"
                    for item in self.committed.get(key, [])
                ),
                *(line.rstrip() for line in stat.stdout.splitlines()),
            ]
            screen.section(f"{key}: {old[:12]} → {new[:12]}", [Text(f"  {row}") for row in rows])


def build(
    session: Session,
    run: Record,
    target: Manifest,
    copies: dict[str, Path],
    mains: Mapping[str, str],
    held: Mapping[str, Held],
    standing: Standing,
    *,
    refs: Mapping[str, str] | None = None,
    start: str | None = None,
) -> Preparing:
    """Build ``target`` in ``copies``, each fetched at its `main`, ``mains``: each repository
    `differing` names, on its branch."""
    building = Preparing(
        session,
        run,
        target,
        copies,
        base=mains,
        held=held,
        standing=standing,
        refs=refs,
        start=start,
    )
    building.build()
    return building


class Opening:
    """A build's pull requests: each branch pushed where it differs, and one pull request per
    repository opened or retitled; your own that the build no longer needs closed."""

    def __init__(
        self,
        building: Preparing,
        built: dict[str, str],
        option: str,
        sources: Collection[str] | None = None,
    ):
        self.building = building
        self.session = building.session
        self.screen = building.screen
        self.instance = building.instance
        self.record = building.record
        self.copies = building.copies
        self.manifest = building.manifest
        self.built = built
        # The target as the command names it: `--to 2026.11.0` or `--source <template>=<ref>`.
        self.option = option
        # The templates `--source` names, whose branches alone are this target's; None for `--to`.
        self.sources = sources
        self.command = f"dp-instance prepare {option} --open-prs"
        # GitHub's branch as each copy fetched it, which each push leases.
        self.leases = {
            key: gitops.branches({key: self.copies[key]}, building.branch_of(key)).get(key, "")
            for key in built
        }

    def url(self, repository: str) -> str:
        return gitops.origin(self.copies[repository]) or ""

    def viewer(self, repository: str) -> str:
        """The login the GitHub CLI is signed in with where the repository is."""
        return self.session.viewer(self.copies[repository], self.url(repository))

    # What it refuses -------------------------------------------------------------------------

    def open_branches(self) -> dict[str, list[dict]]:
        """The open pull requests into `main` of dp-instance's branches: each in a repository this
        build pushes to, and elsewhere only this target's own branch, asked only where GitHub had
        that branch as the copy fetched it."""
        found = {}
        for key, copy in self.copies.items():
            branch = self.building.branch_of(key)
            if key in self.built:
                listed = branches.open_dp_instance(copy, self.url(key))
            elif (self.sources is None or key in self.sources) and gitops.branches(
                {key: copy}, branch
            ):
                listed = github.pulls(copy, self.url(key), state="open", head=branch)
            else:
                continue
            found[key] = [item for item in listed if item["base"] == "main"]
        return found

    def refuse_others(self, found: Mapping[str, list[dict]]) -> None:
        """Stop before any push while another person's pull request of a source branch this build
        pushes is open: two people's sources of one template would overwrite each other."""
        if self.sources is None:
            return
        for key in self.built:
            for item in found[key]:
                if item["branch"] == self.building.branch_of(key) and (
                    item["author"] != self.viewer(key)
                ):
                    raise Stop(
                        "failed",
                        f"{item['author']}'s pull request {item['url']} ({item['branch']}) is "
                        f"open in {key}. Nothing has changed. It merges or closes first.",
                        reason="foreign-pull-request",
                        pull_request=item["url"],
                    )

    def refuse_foreign(self) -> None:
        """Stop before any push while GitHub's branch holds a commit dp-instance didn't write,
        which the push would discard; a person's configuration commit is kept (`replay`)."""
        lines = [
            line
            for key, lease in self.leases.items()
            if lease
            for line in branches.foreign_said(
                self.copies[key],
                key,
                branches.split_foreign(self.copies[key], self.building.base[key], lease)[1],
            )
        ]
        if not lines:
            return
        listed = "\n".join(lines)
        raise Stop(
            "failed",
            f"GitHub's {', '.join(self.building.branches)} holds commits dp-instance didn't "
            f"write:\n{listed}\n\nA person commits only values under config/ to a platform- branch. "
            "Move the listed commits to a branch of your own and remove them from the platform- "
            f"branch, then run `{self.command}` again. Nothing was pushed.",
            reason="foreign-commit",
        )

    def refuse_moved(self) -> None:
        """Stop before anything is pushed while any of the branches on GitHub moved since it was
        fetched, since a push leased to it would be refused after others landed."""
        moved = []
        for key in self.built:
            name = f"refs/heads/{self.building.branch_of(key)}"
            if gitops.remote_refs(self.url(key), name).get(name, "") != self.leases[key]:
                moved.append(key)
        if moved:
            raise Stop(
                "failed",
                f"{', '.join(moved)}'s branch on GitHub changed after this prepare fetched it, as "
                "when someone pushed to it, so nothing was pushed and its pull requests are as "
                "they were.",
                reason="lease",
                moved=moved,
            )

    # What it writes --------------------------------------------------------------------------

    def replay(self) -> None:
        """Put each person's configuration commit on GitHub's branch, in order, onto this build,
        each keeping its author and message; a commit that doesn't apply stops it before any
        push."""
        for key, lease in self.leases.items():
            if not lease:
                continue
            copy = self.copies[key]
            kept, _ = branches.split_foreign(copy, self.building.base[key], lease)
            failed = gitops.cherry_pick(copy, kept)
            if failed is not None:
                said = gitops.git("log", "-1", "--abbrev=12", "--format=%h %s", failed, cwd=copy)
                raise Stop(
                    "failed",
                    f"Your commit {said.stdout.strip()} in {key} doesn't apply to this build: "
                    "commit its values again on the new branch. Nothing was pushed.",
                    reason="configuration-commit",
                    repository=key,
                    commit=failed,
                )
            if kept:
                self.built[key] = gitops.head(copy)

    def close_stale(self, found: Mapping[str, list[dict]]) -> list[str]:
        """Close your own open pull request of another dp-instance branch in each repository this
        build pushes to, and of this target's branch in one it no longer changes; another
        person's is noted. The pull requests closed."""
        closed = []
        for key, items in found.items():
            own = self.building.branch_of(key)
            for item in items:
                if key in self.built and item["branch"] == own:
                    if item["author"] != self.viewer(key):
                        self.screen.note(f"{self.others(item, key)} This prepare updates it.")
                    continue
                if item["author"] != self.viewer(key):
                    self.screen.note(self.others(item, key))
                    continue
                release = targets.release(self.manifest)
                why = (
                    f"{release} no longer changes {key}"
                    if item["branch"] == own
                    else f"{release} replaces {item['branch']}"
                )
                github.close(
                    self.copies[key],
                    self.url(key),
                    item["number"],
                    f"Closed by dp-instance: {why}.",
                )
                self.screen.note(targets.said(f"Closed {item['url']}: {why}", self.manifest))
                closed.append(item["url"])
        return closed

    @staticmethod
    def others(item: dict, repository: str) -> str:
        """Another person's pull request, as a note names it."""
        return (
            f"{item['author']}'s pull request {item['url']} ({item['branch']}) is open in "
            f"{repository}."
        )

    def push(self, repository: str, commit: str) -> None:
        """Push the built commit to the branch on GitHub, only while that branch is at its lease:
        the commit fetched, or none when GitHub had no branch."""
        copy = self.copies[repository]
        branch = self.building.branch_of(repository)
        # An explicit push URL, because Git applies no `pushInsteadOf` rule to one.
        found = gitops.remote_git(
            "-c",
            f"remote.origin.pushurl={self.url(repository)}",
            "push",
            "--quiet",
            f"--force-with-lease=refs/heads/{branch}:{self.leases[repository]}",
            "origin",
            f"{commit}:refs/heads/{branch}",
            cwd=copy,
            answer=lambda found: LEASE_REJECTED.search(found.stderr) is not None,
        )
        if found.ok:
            return
        raise Stop(
            "failed",
            f"{repository}'s {branch} on GitHub changed after this prepare fetched it, as when "
            "someone pushed to it, so nothing was pushed to it and its pull request is as it was.",
            reason="lease",
        )

    def open(self) -> dict[str, dict]:
        """Push each built branch where it differs, and open, or retitle, each repository's
        pull request; each pull request by repository, `{"number", "url"}`."""
        found = self.open_branches()
        self.refuse_others(found)
        self.refuse_foreign()
        self.refuse_moved()
        self.replay()
        self.close_stale(found)
        opened: dict[str, dict] = {}
        pushed: list[str] = []
        same = {
            key: bool(self.leases[key])
            and gitops.tree(self.copies[key], commit)
            == gitops.tree(self.copies[key], self.leases[key])
            for key, commit in self.built.items()
        }
        held_now = {
            key: [item for item in found[key] if item["branch"] == self.building.branch_of(key)]
            for key in self.built
        }
        # An idle rerun leaves each description as it is, with any edit made in GitHub; one that
        # pushes or opens a pull request writes each, so every one names it.
        needing = self.building.needing(self.built)
        # A build that left settings needing a value keeps each list current as values land.
        describing = (
            not all(same.values()) or not all(held_now.values()) or bool(self.building.needs_values)
        )
        try:
            for key, commit in self.built.items():
                branch = self.building.branch_of(key)
                if same[key]:
                    self.screen.print(Text(f"{key}: as pushed"))
                else:
                    self.push(key, commit)
                    pushed.append(key)
                held = held_now[key]
                ref = self.building.refs.get(key)
                title, body = pull_title(self.manifest, key, ref), self.body(key, needing)
                if held:
                    if describing:
                        github.describe(
                            self.copies[key], self.url(key), held[0]["number"], title, body
                        )
                    opened[key] = {"number": held[0]["number"], "url": held[0]["url"], "new": False}
                else:
                    created = github.create(self.copies[key], self.url(key), branch, title, body)
                    opened[key] = {**created, "new": True}
                if len(opened) == 1:
                    self.screen.blank()
                    self.screen.print(Text("Pull requests:"))
                url = opened[key]["url"]
                self.screen.print(Text.assemble("- ", link(url, url)))
                self.screen.emit(
                    {"event": "pull_request", "run": self.record.id, "repository": key, "url": url}
                )
        except github.SignedOut as stop:
            raise stop.after(self.partly(pushed)) from None
        except Stop as stop:
            if not pushed:
                raise
            raise Stop(
                stop.status,
                f"{stop.message} Before it stopped, {self.partly(pushed)}.",
                **stop.detail,
            ) from None
        return opened

    def partly(self, pushed: list[str]) -> str:
        """What a prepare stopped part way through opening did, and the command that finishes."""
        if not pushed:
            return "nothing was pushed"
        return (
            f"{', '.join(pushed)} pushed, so its pull requests may be partly opened. Then run "
            f"`{self.command}` to finish it"
        )

    def body(self, repository: str, needing: Sequence[dict] = ()) -> str:
        """A pull request's description: what it changes and its release notes, each of its
        settings needing your value, its sibling pull requests, then the files the build
        restored over an edit."""
        building = self.building
        restored = [
            f"- {key}: {span(path)}"
            f"{', which the template dropped' if path in building.removed.get(key, []) else ''}"
            for key, paths in building.restored.items()
            for path in dict.fromkeys(paths)
        ]
        own = [item for item in needing if item["repository"] == repository]
        needs = (
            [
                NEEDS_VALUES,
                *(f"- `{item['file']}`: `{dotted(item['path'])}`" for item in own),
                "",
                f"Commit each value on {self.building.branch_of(repository)}, then run "
                f"`dp-instance plan {self.option} --update-prs`.",
                "",
            ]
            if own
            else []
        )
        rest = [
            *needs,
            f"One of the pull requests of {targets.release(self.manifest)}, one per repository it "
            f"changes. {TOGETHER}",
            "",
            f"`dp-instance plan {self.option} --update-prs` writes the plan in a comment.",
        ]
        return composed(self.what(repository), rest, restored)

    def what(self, repository: str) -> list[str]:
        """What the pull request changes, and its release notes."""
        building = self.building
        old = building.held[repository].commit[:12]
        new = self.manifest.templates[repository].commit[:12]
        start = (
            f" from Platform {building.start}"
            if building.start and building.start != self.manifest.platform_version
            else ""
        )
        lines = [
            f"Brings {self.instance.key}'s {repository}{start} to "
            f"{targets.release(self.manifest)}: {old} → {new}."
        ]
        if self.manifest.sources:
            lines += [
                "",
                "Template sources:",
                "",
                *(f"- {item}" for item in targets.sources(self.manifest)),
                "",
            ]
        if building.versions:
            lines.append(f"Release notes: {', '.join(map(notes_url, building.versions))}")
        return lines

    # Auto-merge ------------------------------------------------------------------------------

    def auto_merge(self, opened: Mapping[str, dict]) -> dict[str, str]:
        """Turn on auto-merge on each pull request, then wait for each to merge or close, reading
        each state every `MERGE_POLL_SECONDS` for at most `MERGE_WAIT_SECONDS`; each state by URL.
        A read GitHub fails is tried again at the next, and Ctrl-C ends the wait, with auto-merge
        left on."""
        urls = [item["url"] for item in opened.values()]
        for key, item in opened.items():
            try:
                github.auto_merge(self.copies[key], item["url"])
            except Stop as stop:
                raise Stop(
                    "failed",
                    f"Opened: {', '.join(urls)}. Auto-merge isn't on for {item['url']}: "
                    f"{stop.message.rstrip('.')}.",
                    reason="auto-merge",
                ) from None
            self.screen.print(Text(f"Auto-merge on: {item['url']}"))
        states = {url: "open" for url in urls}
        started = clock.monotonic()
        try:
            while True:
                for key, item in opened.items():
                    url = item["url"]
                    if states[url] != "open":
                        continue
                    try:
                        states[url] = github.state(self.copies[key], url)
                    except github.SignedOut as stop:
                        raise stop.after(f"{', '.join(urls)} opened with auto-merge on") from None
                    except Stop:
                        continue
                    if states[url] == "merged":
                        self.screen.print(Text(f"Merged: {url}"))
                    elif states[url] == "closed":
                        self.screen.print(Text(f"Closed without merging: {url}"))
                if "open" not in states.values():
                    return states
                if clock.monotonic() - started >= MERGE_WAIT_SECONDS:
                    break
                with self.screen.busy("Waiting for the pull requests to merge"):
                    clock.sleep(MERGE_POLL_SECONDS)
        except KeyboardInterrupt:
            pass
        for url, state in states.items():
            if state == "open":
                self.screen.print(Text(f"Waiting for its checks: {url}"))
        return states


def opened_result(
    building: Preparing,
    opened: Mapping[str, dict],
    states: Mapping[str, str] | None,
    needs: Sequence[dict] = (),
) -> Result:
    """End a prepare that opened its pull requests: changes while any is left to merge or was
    closed while auto-merge waited, no-changes once every one merged."""
    left = {
        key: item["url"]
        for key, item in opened.items()
        if states is None or states.get(item["url"]) != "merged"
    }
    closed = [url for url in left.values() if states is not None and states.get(url) == "closed"]
    waiting = len(left) - len(closed)
    requests = [{"repository": key, **item} for key, item in opened.items()]
    if not left:
        message = "Every pull request merged. Apply deploys it."
        status = NO_CHANGES
    elif states is not None:
        said = []
        if closed:
            said.append(f"Closed without merging: {', '.join(closed)}.")
        if waiting:
            said.append(
                f"{_count(waiting, 'pull request', 'pull requests')} not merged yet. Apply once "
                "it merges."
            )
        message = " ".join(said)
        status = CHANGES
    else:
        new = sum(1 for item in opened.values() if item["new"])
        counts = [
            f"{said}: {_count(number, 'pull request', 'pull requests')}"
            for said, number in (
                ("Opened", new),
                ("updated" if new else "Updated", len(opened) - new),
            )
            if number
        ]
        message = f"{', '.join(counts)} to review in GitHub. {TOGETHER}"
        status = CHANGES
    building.record.complete(status, message)
    building.screen.ending(status, message)
    return Result(
        "prepare",
        status,
        message,
        {"run": building.record.id, "pull_requests": requests, "needs_values": list(needs)},
        tuple(
            Left(None, CHANGE, f"{key}: {url} {'closed' if url in closed else 'to merge'}")
            for key, url in left.items()
        ),
    )


def nothing_to_prepare(
    session: Session, run: Record, target: Manifest, *, held_files: bool = False
) -> Result:
    """End a prepare whose target differs from `main` in no template, or, with ``held_files``,
    whose build changes no repository's files."""
    title, release = targets.title(target), targets.release(target)
    held = (
        "main holds the files of the commits"
        if held_files
        else "main runs every template at the commits"
    )
    message = f"Nothing to prepare: {held} {title} names."
    run.complete(NO_CHANGES, message)
    session.screen.ending(
        NO_CHANGES, targets.said(f"Nothing to prepare: {held} {release} names", target)
    )
    return Result("prepare", NO_CHANGES, message, {"run": run.id})


def not_pushed(building: Preparing, option: str, needs: Sequence[dict] = ()) -> Result:
    """End a prepare without `--open-prs`: what it built, and the command that opens it."""
    message = f"Nothing pushed. dp-instance prepare {option} --open-prs opens its pull requests."
    building.record.complete(CHANGES, message)
    building.screen.ending(CHANGES, message)
    return Result(
        "prepare", CHANGES, message, {"run": building.record.id, "needs_values": list(needs)}
    )


def branch_refs(named: Mapping[str, str] | None) -> dict[str, str]:
    """The branch each source `--source` named was taken from, which its pull request's title
    carries; a commit named by its SHA has none."""
    return {key: ref for key, ref in (named or {}).items() if not gitops.COMMIT.fullmatch(ref)}
