"""Whose a template's source on `main` is, and whose source branch is open.

A source is a template commit no published release holds, which `prepare --source` merged into
the template's Component Repository. Whoever merged its record last owns it: another person's is
replaced or put back only once asked.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import branches, github, gitops
from .instance import SourceRecord
from .manifest import Manifest, Releases
from .outcome import Stop
from .session import Session
from .shared import Stored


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
    releases: Releases,
    recorded: Mapping[str, SourceRecord],
    copies: Mapping[str, Path],
    urls: Mapping[str, str],
) -> list[Source]:
    """Each template whose recorded commit no published release holds, with who last merged its
    template source record on `main`."""
    found = []
    for template, item in sorted(recorded.items()):
        if releases.released(template, item.commit):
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


def status_lines(sources: list[Source], stored: list[Stored], base: Manifest | None) -> list[dict]:
    """Each source as `status` lists it: its template, commit, the ref a stored manifest names it
    by, who merged it, and the commit of the release `main` is built on, ``base``, None when it
    names none."""
    refs = {
        (template, entry.manifest.sources[template]): ref
        for entry in stored
        for template, ref in entry.refs.items()
        if template in entry.manifest.sources
    }
    return [
        {
            "template": source.template,
            "commit": source.commit,
            "ref": refs.get((source.template, source.commit)),
            "by": source.by,
            "release_commit": base.sources.get(source.template) if base is not None else None,
        }
        for source in sources
    ]
