"""The Membership List, `config/infrastructure/components.json` in the Client Infrastructure
Repository: the instance's components, and the address of each repository it has.

The Infrastructure template's components live in the Infrastructure repository, at the
`repository_url` its `component_setup.json` names. Any other component's entry names its
`repository`, which `component init` writes. Any other address an entry holds is never read.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .instance import COMPONENTS, INFRASTRUCTURE
from .outcome import failed

SETUP = Path("config/infrastructure/component_setup.json")
# The list's schema versions this dp-instance reads.
SCHEMAS = (2, 3)
# A repository's canonical GitHub address: HTTPS, host, owner and name.
ADDRESS = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _json(path: Path, revision: str | None = None) -> dict:
    """A file of the checkout's, or at ``revision`` of its repository, as a JSON object."""
    if revision is None:
        text = path.read_text(encoding="utf-8")
    else:
        checkout = next(item for item in path.parents if (item / ".git").exists())
        shown = gitops.show(checkout, revision, path.relative_to(checkout).as_posix())
        if shown is None:
            raise ValueError
        text = shown
    found = json.loads(text)
    if not isinstance(found, dict):
        raise ValueError
    return found


def members(checkout: Path, revision: str | None = None) -> dict[str, dict]:
    """The components the list in ``checkout``, or at ``revision``, names, each by its key with
    its entry."""
    try:
        document = _json(checkout / COMPONENTS, revision)
        schema = document.get("schema_version")
        if isinstance(schema, int) and schema not in SCHEMAS:
            raise failed(
                f"{checkout / COMPONENTS} is at schema version {schema}, which this dp-instance doesn't "
                "read; nothing has changed. Run `dp-instance self update`."
            )
        found = document["components"]
        if not isinstance(found, dict) or not all(
            isinstance(member, dict) and isinstance(member.get("template"), str)
            for member in found.values()
        ):
            raise ValueError
    except (OSError, ValueError, KeyError):
        raise failed(f"{checkout / COMPONENTS} can't be read; nothing has changed.") from None
    return found


@dataclass(frozen=True)
class Membership:
    """The list as one Infrastructure checkout holds it."""

    checkout: Path
    members: dict[str, dict]
    # The Infrastructure repository's address.
    infrastructure: str

    @classmethod
    def read(cls, checkout: Path, revision: str | None = None) -> Membership:
        """The list in ``checkout``, or at ``revision``, with the Infrastructure repository's
        address."""
        listed = members(checkout, revision)
        try:
            address = _json(checkout / SETUP, revision)["repository_url"]
            if not isinstance(address, str) or not ADDRESS.fullmatch(address):
                raise ValueError
        except (OSError, ValueError, KeyError):
            raise failed(
                f"{checkout / SETUP} names no repository_url, the Infrastructure repository's address; "
                "nothing has changed."
            ) from None
        return cls(checkout, listed, address)

    def repository(self, key: str) -> str:
        """The address of the repository that holds the component."""
        member = self.members[key]
        if member["template"] == INFRASTRUCTURE:
            return self.infrastructure
        found = member.get("repository")
        if not isinstance(found, str) or not ADDRESS.fullmatch(found):
            raise failed(
                f"{COMPONENTS} names no repository for {key}, which isn't in the Infrastructure "
                "repository; nothing has changed."
            )
        return found

    @property
    def repositories(self) -> list[str]:
        """The components' repositories, each once."""
        return sorted({self.repository(key) for key in self.members})

    def check_address(self, address: str) -> None:
        """Refuse an address a joining component's repository can't have."""
        host = gitops.parse_repository_url(self.infrastructure)[0]
        if (
            not ADDRESS.fullmatch(address)
            or address.endswith(".git")
            or gitops.parse_repository_url(address)[0] != host
        ):
            raise failed(
                f"{address} isn't a repository address the list takes: https://{host}/<owner>/<name>, "
                "on the Infrastructure repository's host, with no .git; nothing was made."
            )
        if gitops.same_repository(address, self.infrastructure):
            raise failed(
                f"{address} is the Infrastructure repository, which holds only {INFRASTRUCTURE}'s "
                "components; nothing was made."
            )

    def joining(self, keys: tuple[str, ...], template: str, address: str) -> dict[str, dict]:
        """The entries to add for a joining template's components, each naming its repository.
        A component the list already holds for that template, at that address, is left out."""
        self.check_address(address)
        added = {}
        for key in keys:
            member = self.members.get(key)
            if member is None:
                added[key] = {"template": template, "repository": address}
            elif member.get("template") != template or member.get("repository") != address:
                raise failed(
                    f"{COMPONENTS} lists {key} already, from {member.get('template')} at "
                    f"{member.get('repository') or 'the Infrastructure repository'}; nothing was made."
                )
        return added

    def write(self, entries: dict[str, dict]) -> None:
        """Add ``entries`` to the list, keeping everything else, in the form the components'
        own commands write it, with Unix line endings."""
        path = self.checkout / COMPONENTS
        document = _json(path)
        if document.get("schema_version") == 3:
            # Every entry of the list at schema 3 says whether it is deployed.
            entries = {key: {**item, "enabled": True} for key, item in entries.items()}
        document["components"].update(entries)
        text = json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")
