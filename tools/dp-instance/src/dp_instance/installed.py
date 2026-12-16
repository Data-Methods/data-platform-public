"""This dp-instance's version.

dp-instance's version is set in `tools/dp-instance/pyproject.toml` and published as the tag
`dp-instance/X.Y.Z` on data-platform-public. A release whose manifest names contract numbers
this version doesn't read, or an oldest dp-instance newer than this one,
is refused, naming the version that runs it. dp-instance never replaces itself while a command
runs a release.
"""

from __future__ import annotations

import json
import re
from importlib import metadata

from .outcome import Stop

VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# A repository on GitHub, as an install from it records its address, and a full commit.
GITHUB = re.compile(r"(?:git\+)?https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?")
COMMIT = re.compile(r"[0-9a-f]{40}")
# The Development Repository of data-platform-public, from which only a candidate installs.
DEVELOPMENT = "/data-platform-public-dev"


def version() -> str | None:
    """The installed version, or None when dp-instance isn't installed as a package."""
    try:
        return metadata.version("dp-instance")
    except metadata.PackageNotFoundError:
        return None


def origin() -> tuple[str, str] | None:
    """The GitHub repository, `OWNER/NAME`, and commit the install came from, as its
    `direct_url.json` records them; None for any other install."""
    try:
        text = metadata.distribution("dp-instance").read_text("direct_url.json")
        found = json.loads(text or "")
    except (metadata.PackageNotFoundError, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    url, vcs = found.get("url"), found.get("vcs_info")
    commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
    match = GITHUB.fullmatch(url) if isinstance(url, str) else None
    if match is None or not isinstance(commit, str) or COMMIT.fullmatch(commit) is None:
        return None
    return match.group(1), commit


def said() -> str:
    """This dp-instance as `--version` prints it, with its commit when it came from the
    Development Repository."""
    own = version()
    if own is None:
        return "dp-instance (a local copy, not a published version)"
    found = origin()
    if found is not None and found[0].endswith(DEVELOPMENT):
        return f"dp-instance {own} ({found[1][:7]}, unpublished)"
    return f"dp-instance {own}"


def shown(own: str | None) -> str:
    """This dp-instance as a sentence names it."""
    return f"dp-instance {own}" if own else "a local copy of dp-instance"


def key(value: str) -> tuple[int, int, int]:
    """A version as numbers, so 2.10.0 is newer than 2.9.0."""
    match = VERSION.fullmatch(value)
    if match is None:
        raise ValueError(f"{value} isn't a dp-instance version (X.Y.Z).")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def at_least(installed: str | None, minimum: str) -> bool:
    return (
        installed is not None
        and VERSION.fullmatch(installed) is not None
        and key(installed) >= key(minimum)
    )


def below(minimum: str | None) -> bool:
    """Whether this dp-instance is older than ``minimum``; a local copy, with no version, never
    is."""
    own = version()
    return minimum is not None and own is not None and not at_least(own, minimum)


def stamped(document: dict) -> dict:
    """A file's document with the version of dp-instance that writes it."""
    return {**document, "dp_instance": version()}


def refuse_newer(document: object, name: str) -> None:
    """Refuse a file a newer major of dp-instance wrote, whose meaning this one can't know.

    A file without the version was written by an earlier dp-instance and is read as it is. Each
    Platform Release names one major, and a fix release changes no stored state, so only the
    major counts.
    """
    own = version()
    writer = document.get("dp_instance") if isinstance(document, dict) else None
    if (
        own is None
        or VERSION.fullmatch(own) is None
        or not isinstance(writer, str)
        or VERSION.fullmatch(writer) is None
        or key(writer)[0] <= key(own)[0]
    ):
        return
    raise Stop(
        "failed",
        f"{name} was written by dp-instance {writer}, newer than this one; nothing has changed. "
        "Run `dp-instance self update`.",
        reason="newer-writer",
    )
