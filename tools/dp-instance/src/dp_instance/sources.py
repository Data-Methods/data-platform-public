"""Whose a template's source on `main` is, and whose source branch is open.

A source is a template commit with no Template Version, which `prepare --source` merged into the
template's Component Repository. Whoever merged its record last owns it: another person's is
replaced or put back only once asked. The branch it was named by travels in its pull request's
squash title, and the release commit it replaced is the newest earlier record with a Template
Version, both read from `main`'s history of the record.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import active, branches, github, gitops
from .active import Held
from .instance import SOURCE_RECORD
from .outcome import Stop
from .session import Session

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
    it, and the release commit and Template Version it replaced; None for what `main` doesn't
    say. Nothing is fetched."""
    lines = []
    for source in sources:
        history = _history(copies[source.template])
        named = TITLE.fullmatch(history[0][1]) if history else None
        release = next(
            (
                found
                for commit, _ in history[1:]
                if (found := active.at(copies[source.template], commit)) is not None
                and found.version is not None
            ),
            None,
        )
        lines.append(
            {
                "template": source.template,
                "commit": source.commit,
                "ref": named.group("ref") if named else None,
                "by": source.by,
                "release_commit": release.commit if release is not None else None,
                "release_version": release.version if release is not None else None,
            }
        )
    return lines
