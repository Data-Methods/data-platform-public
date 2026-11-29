"""The Membership List, `config/infrastructure/components.json` in the Client Infrastructure
Repository: the instance's components, and the address of each repository it has.

The Infrastructure template's components live in the Infrastructure repository, at the
`repository_url` its `component_setup.json` names. Any other component's entry names its
`repository`, which `component init` writes. A Managed Repository's address is the
`managed_repository.name` its component's `source_control.json` configures, in the
Infrastructure repository's organization. Any other address an entry holds is never read.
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
# The list's schema versions this dp-instance reads: 1 holds every address, 2 only those the
# platform can't work out.
SCHEMAS = (1, 2)
# A repository's canonical GitHub address: HTTPS, host, owner and name.
ADDRESS = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _json(path: Path) -> dict:
    found = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(found, dict):
        raise ValueError
    return found


def members(checkout: Path) -> dict[str, dict]:
    """The components the list in ``checkout`` names, each by its key with its entry."""
    try:
        document = _json(checkout / COMPONENTS)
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
    def read(cls, checkout: Path) -> Membership:
        """The list in ``checkout``, with the Infrastructure repository's address."""
        listed = members(checkout)
        try:
            address = _json(checkout / SETUP)["repository_url"]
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

    @property
    def managed(self) -> dict[str, str]:
        """Each Managed Repository's address, mapped to the component that maintains it."""
        found = {}
        for key, member in sorted(self.members.items()):
            if member.get("managed_repositories"):
                found[self.managed_repository(key)] = key
        return found

    def managed_repository(self, key: str) -> str:
        """The address of the Managed Repository the component maintains, in the Infrastructure
        repository's organization."""
        path = Path("config", key, "source_control.json")
        try:
            name = _json(self.checkout / path)["managed_repository"]["name"]
            if not isinstance(name, str) or not name:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise failed(
                f"{path.as_posix()} names no managed_repository.name, the name of {key}'s Managed "
                "Repository; nothing has changed."
            ) from None
        return f"{self.infrastructure.rsplit('/', 1)[0]}/{name}"

    def separate(self) -> None:
        """Stop when a component's repository is a Managed Repository, which must be a
        repository of its own."""
        managed = self.managed
        for url in self.repositories:
            found = next((item for item in managed if gitops.same_repository(url, item)), None)
            if found is not None:
                raise failed(
                    f"{COMPONENTS} names {url} as a component's repository, and it is the Managed "
                    f"Repository {managed[found]} maintains, a repository of its own; nothing has changed."
                )

    def joining(self, keys: tuple[str, ...], template: str, address: str) -> dict[str, dict]:
        """The entries to add for a joining template's components, each naming its repository.
        A component the list already holds for that template, at that address, is left out."""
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
        managed = next((url for url in self.managed if gitops.same_repository(address, url)), None)
        if managed is not None:
            raise failed(
                f"{address} is the Managed Repository {self.managed[managed]} maintains, which is no "
                "component's own; nothing was made."
            )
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
        document["components"].update(entries)
        text = json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")
