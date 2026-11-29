"""This dp-instance's version.

dp-instance's version is set in `tools/dp-instance/pyproject.toml` and published as the tag
`dp-instance/X.Y.Z` on data-platform-public. A release whose manifest names contract numbers
this version doesn't read (`manifest.INTERFACES`), or an oldest dp-instance newer than this one,
is refused, naming the version that runs it. dp-instance never replaces itself while a command
runs a release.
"""

from __future__ import annotations

import re
from importlib import metadata

VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def version() -> str | None:
    """The installed version, or None when dp-instance isn't installed as a package."""
    try:
        return metadata.version("dp-instance")
    except metadata.PackageNotFoundError:
        return None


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
