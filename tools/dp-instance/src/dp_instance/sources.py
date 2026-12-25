"""Whose a template's source on `main` is, and whose source branch is open.

A source is a template commit with no Template Version, which `prepare --source` merged into the
template's Component Repository. Whoever merged its record last owns it: another person's is
replaced or put back only once asked. The branch it was named by travels in its pull request's
squash title, read from `main`'s history of the record. Whether it holds exactly its template's
`main` is GitHub's to say, since a squash merge leaves no history that could.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import active, branches, generated, github, gitops, processes
from .active import Held
from .instance import SOURCE_RECORD, SourceRecord
from .outcome import Stop
from .session import Session

# Where a template's source holds its sample configuration: each configuration document its code
# reads, at the schema version it reads. An older document migrates forward; a newer one, or one
# the sample lacks, is a configuration schema raise that template doesn't have.
SAMPLE = "sample-config"
# A source pull request's squash title, `Template source: <template> at <short commit>`, with
# `, from <ref>` when a branch named it, and GitHub's ` (#<number>)` after it.
TITLE = re.compile(r"Template source: \S+ at [0-9a-f]{7}(?:, from (?P<ref>\S+?))?(?: \(#\d+\))?")


@dataclass(frozen=True)
class Source:
    """A template's source on `main`: its commit, who merged it and whether it is yours."""

    template: str
    commit: str
    by: str
    mine: bool


def _mine(session: Session, copy: Path, url: str, author: github.Author) -> bool:
    """Whether you merged a commit: by GitHub's login when GitHub knows one, else by the Git
    author's email and the one you commit with here. One neither decides is another person's."""
    if author.login:
        return author.login == session.viewer(copy, url)
    yours = gitops.author_email(copy)
    return bool(author.email and yours) and author.email.lower() == (yours or "").lower()


def on_main(
    session: Session,
    held: Mapping[str, Held],
    copies: Mapping[str, Path],
    urls: Mapping[str, str],
) -> list[Source]:
    """Each template at a source on `main`, with who last merged its template source record."""
    found = []
    for template, item in sorted(held.items()):
        if item.version is not None:
            continue
        copy, url = copies[template], urls[template]
        author = github.last_author(copy, url)
        by = author.login or author.name
        found.append(Source(template, item.commit, by, _mine(session, copy, url, author)))
    return found


def open_by(copy: Path, url: str, branch: str) -> dict | None:
    """The open pull request of ``branch`` in the repository at ``url``, with its author."""
    found = github.pulls(copy, url, state="open", head=branch)
    return found[0] if found else None


def refuse_open(
    session: Session, copies: Mapping[str, Path], urls: Mapping[str, str], *, refusing: bool
) -> None:
    """Refuse a source of a template while another person's pull request of its source branch is
    open; without ``refusing``, note it."""
    for template, copy in copies.items():
        url = urls[template]
        found = open_by(copy, url, branches.source_branch(template))
        if found is None or found["author"] == session.viewer(copy, url):
            continue
        said = (
            f"{found['author']}'s pull request {found['url']} ({found['branch']}) is open in "
            f"{template}."
        )
        if not refusing:
            session.screen.note(said)
            continue
        raise Stop(
            "failed",
            f"{said} Nothing has changed. It merges or closes first.",
            reason="foreign-pull-request",
        )


def ask_replace(
    session: Session,
    sources: list[Source],
    commits: Mapping[str, str],
    *,
    put_back: str | None,
    asking: bool,
) -> None:
    """Ask before replacing each source another person merged with ``commits``' commit; without
    ``asking`` each is a note. ``put_back`` names the target a `--to` puts it back to."""
    screen = session.screen
    for source in sources:
        new = commits.get(source.template)
        if new is None or new == source.commit or source.mine:
            continue
        said = f"{source.template} runs {source.by}'s source {source.commit[:12]}, merged on main."
        question = (
            f"Put it back to {new[:12]}, which {put_back} names?"
            if put_back is not None
            else f"Replace it with {new[:12]}?"
        )
        if not asking or session.options.auto_approve:
            screen.note(said)
            continue
        if not session.interactive:
            raise Stop(
                "decision",
                f"{said} Nothing has changed. Run it at a terminal, or with --auto-approve.",
                reason="foreign-source",
            )
        if screen.choose([("y", "replace"), ("n", "stop")], f"{said} {question}") != "y":
            raise Stop("failed", "Nothing has changed.", reason="declined")


def _history(copy: Path) -> list[tuple[str, str]]:
    """Each commit of the copy's `main` that changed its template source record, newest first,
    with its subject."""
    found = gitops.git(
        "log", "--format=%H %s", "--", SOURCE_RECORD.as_posix(), cwd=copy, check=False
    )
    return [
        (line[:40], line[41:])
        for line in found.stdout.splitlines()
        if gitops.COMMIT.fullmatch(line[:40])
    ]


def status_lines(sources: list[Source], copies: Mapping[str, Path]) -> list[dict]:
    """Each source as `status` lists it: its template, commit, the ref it was named by, who merged
    it, its template's Development Repository `main` commit, and whether the source holds
    exactly `main`'s files; None for a ref `main`'s history doesn't say."""
    lines = []
    for source in sources:
        copy = copies[source.template]
        history = _history(copy)
        named = TITLE.fullmatch(history[0][1]) if history else None
        record = SourceRecord.read(copy)
        if record is None:
            raise Stop("failed", f"{source.template}'s main has no template source record.")
        url = record.development_url
        main_commit, main_tree = github.tree(copy, url, "main")
        _, tree = github.tree(copy, url, source.commit)
        lines.append(
            {
                "template": source.template,
                "commit": source.commit,
                "ref": named.group("ref") if named else None,
                "by": source.by,
                "main_commit": main_commit,
                "at_main": tree == main_tree,
            }
        )
    return lines


def _schema_version(text: str | None) -> int | None:
    """A configuration document's schema version; None for a file that names none."""
    try:
        document = json.loads(text) if text is not None else None
    except ValueError:
        return None
    version = document.get("schema_version") if isinstance(document, dict) else None
    return version if type(version) is int else None


def _documents(copy: Path, commit: str, components: Collection[str]) -> list[str]:
    """Each configuration document of ``components`` at the copy's ``commit``:
    `config/<component>/<name>.json`."""
    folders = [f"config/{component}" for component in sorted(components)]
    listed = gitops.git(
        "ls-tree", "-r", "-z", "--name-only", commit, "--", *folders, cwd=copy
    ).stdout
    return [
        path
        for path in sorted(set(listed.split("\0")) - {""})
        if path.count("/") == 2 and path.endswith(".json")
    ]


def _version_at(copy: Path, commit: str | None, path: str) -> int | None:
    """A configuration document's schema version at the copy's ``commit``; None where it is
    absent or names none."""
    return _schema_version(gitops.show(copy, commit, path)) if commit is not None else None


def unread(
    copy: Path,
    commit: str,
    source: Path,
    components: Collection[str],
    changed: Collection[str],
    before: str | None,
) -> list[str]:
    """Each configuration document of ``components`` at the copy's ``commit`` that the template
    source at ``source`` doesn't read, as its sample configuration says: one at a newer schema
    version than its sample's, or one with no sample that a source's own commit, one of
    ``changed``, added or raised past where it was ``before`` them. An older document with no
    sample is one that template's migrate units remove."""
    found = []
    for path in _documents(copy, commit, components):
        version = _version_at(copy, commit, path)
        if version is None:
            continue
        _, component, name = path.split("/")
        try:
            sample = (source / SAMPLE / component / name).read_text(encoding="utf-8")
        except OSError:
            sample = None
        held = _schema_version(sample)
        if held is not None:
            if version > held:
                found.append(path)
        elif path in changed:
            earlier = _version_at(copy, before, path)
            if earlier is None or version > earlier:
                found.append(path)
    return found


def _conflicting(copy: Path, reverted: str, head: str, skip: Collection[str]) -> tuple[str, str]:
    """The newest later commit that changed a file the revert of ``reverted`` conflicts in, with
    its subject: one of ``skip``, the reverted commits, isn't it."""
    files = gitops.git("diff", "--name-only", "-z", "--diff-filter=U", cwd=copy).stdout
    named = sorted(set(files.split("\0")) - {""})
    later = gitops.git(
        "log", "--format=%H %s", f"{reverted}..{head}", "--", *named, cwd=copy, check=False
    ).stdout.splitlines()
    for line in later:
        if line[:40] not in skip:
            return line[:40], line[41:]
    subject = gitops.git("log", "-1", "--format=%s", reverted, cwd=copy).stdout.strip()
    return reverted, subject


def _main_holds(copy: Path, template: str, source: Path, target: str) -> Callable[[str], bool]:
    """Whether the template's Development Repository `main`, at ``target``, holds a commit: the
    history of ``source``, the template's fetched `main`, is fetched first, without its trees."""
    record = SourceRecord.read(copy)
    if record is None:
        raise Stop("failed", f"{copy.name}'s copy has no template source record.")
    shallow = gitops.git("rev-parse", "--is-shallow-repository", cwd=source).stdout.strip()
    try:
        gitops.remote_git(
            "fetch",
            "--quiet",
            "--filter=tree:0",
            "--no-tags",
            *(["--unshallow"] if shallow == "true" else []),
            record.development_url,
            target,
            cwd=source,
        )
    except Stop as stop:
        raise Stop(
            stop.status,
            f"{template}: main's history couldn't be fetched: {stop.message.rstrip('.')}. "
            "Nothing has changed.",
            **stop.detail,
        ) from None
    held = set(gitops.git("rev-list", target, cwd=source).stdout.split())
    return lambda commit: commit in held


def _on_main(copy: Path, commit: str, holds: Callable[[str], bool]) -> bool:
    """Whether a commit of the record names a commit `main` holds, or a Template Version's."""
    found = active.at(copy, commit)
    return found is not None and (found.version is not None or holds(found.commit))


def _changed(copy: Path, commits: Collection[str], components: Collection[str]) -> set[str]:
    """Each configuration document of ``components`` that one of ``commits`` added or changed."""
    folders = [f"config/{component}" for component in sorted(components)]
    changed: set[str] = set()
    for commit in commits:
        listed = gitops.git(
            "diff-tree",
            "-r",
            "-z",
            "--no-commit-id",
            "--name-only",
            "--diff-filter=AM",
            "--root",
            commit,
            "--",
            *folders,
            cwd=copy,
        ).stdout
        changed |= set(listed.split("\0")) - {""}
    return changed


def put_back(
    copy: Path, template: str, source: Path, components: Collection[str], target: str
) -> dict[str, str] | None:
    """Put the copy back where the template source at ``source``, its `main` at commit
    ``target``, reads its configuration, as before a source's schema raise it doesn't have; the
    commit and its subject, or None when it reads the copy as it is.

    Only the commits that changed the template source record since the newest record naming a
    commit `main` holds, or a Template Version's, are a source's own, and only those are
    reverted: from the newest back to the newest whose configuration that template reads, in one
    commit. A revert that conflicts, no such commit, or configuration still unread after the
    reverts stops with nothing committed.
    """
    head = gitops.head(copy)
    history = _history(copy)
    # Read first as if every document were a source's own, so a copy `main` reads needs no fetch.
    everything = set(_documents(copy, head, components))
    if not unread(copy, head, source, components, everything, None):
        return None
    holds = _main_holds(copy, template, source, target)
    floor = next(
        (index for index, (commit, _) in enumerate(history) if _on_main(copy, commit, holds)),
        len(history),
    )
    own = [commit for commit, _ in history[:floor]]
    changed = _changed(copy, own, components)
    # Where the source's own commits started, the first parent of the oldest.
    before = f"{own[-1]}^" if own else None

    def unread_at(commit: str) -> list[str]:
        return unread(copy, commit, source, components, changed, before)

    left = unread_at(head)
    if not left:
        return None
    record = SourceRecord.read(copy)
    short = record.commit[:7] if record is not None else head[:7]
    reverting: list[str] = []
    for commit, _ in history[: floor + 1]:
        if not unread_at(commit):
            break
        reverting.append(commit)
    else:
        raise Stop(
            "failed",
            f"{template}: putting back {short} finds no earlier commit whose configuration main "
            f"reads. Keep the source with --source {template}=<branch or commit> until main "
            "holds its raise, or put the configuration back by hand. Nothing has changed.",
            reason="put-back",
        )
    if reverting:
        for commit in reverting:
            parents = gitops.git(
                "rev-list", "--parents", "-n", "1", commit, cwd=copy
            ).stdout.split()
            mainline = ("-m", "1") if len(parents) > 2 else ()
            reverted = gitops.git("revert", "--no-commit", *mainline, commit, cwd=copy, check=False)
            if not reverted.ok:
                blamed, subject = _conflicting(copy, commit, head, reverting)
                gitops.git("reset", "--quiet", "--hard", head, cwd=copy)
                raise Stop(
                    "failed",
                    f"{template}: putting back {short} conflicts with {blamed[:7]} ({subject}). "
                    "Revert that change first, or keep the source with "
                    f"--source {template}=<branch or commit>. Nothing has changed.",
                    reason="put-back",
                )
        message = f"Put {template} back from {short} to main"
        trailer = generated.trailer(copy, target)
        processes.run(
            "git", "commit", "--quiet", "--message", message, "--message", trailer, cwd=copy
        )
        left = unread_at(gitops.head(copy))
    if left:
        gitops.git("reset", "--quiet", "--hard", head, cwd=copy)
        raise Stop(
            "failed",
            f"{template}: putting back {short} leaves {', '.join(left)}, which main doesn't read. "
            f"Keep the source with --source {template}=<branch or commit> until main holds its "
            "raise, or put the configuration back by hand. Nothing has changed.",
            reason="put-back",
        )
    return {"commit": gitops.head(copy), "subject": message}
