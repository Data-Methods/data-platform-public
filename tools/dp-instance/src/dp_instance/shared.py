"""The instance's shared state: the `platform-runs` container in its Terraform state account.

`initial-deployment apply` creates the container. dp-instance alone writes it; Terraform never
manages it. Only what every workstation needs is here. A run's record stays on the workstation
that ran it, in `.dp-instance/runs/<run>/`.

    lock                      the run lock: a blob lease, and while it's held, who holds it
    manifest.json             each manifest no published release holds that `main` may be on: a
                              candidate's, or a release's with templates at their sources'
                              commits, with the ref each source was named by; `prepare
                              --open-prs` adds one as it opens its pull requests, and `component
                              init --source` one as a template joins
    behind.json               each component an `apply --component` left behind an output that
                              changed, or may have, if any, until its next apply or a whole one
    runs/<run>/unlocked.json  who cleared the run lock the run held, and when
    change.json               the open change dp-instance 8.0.0 recorded, read until its pull
                              requests merge or close, then removed

The lock and `behind.json` are written only while the command holds the run lock. Any command
writes `manifest.json`, each write holding only while the record is as it read it. The
container's metadata names the Platform Instance, as Component Outputs' does, so another
instance's container is refused. Other files that earlier dp-instance versions left here are left
alone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import blobs, processes
from .blobs import BlobError, Response
from .instance import Instance
from .manifest import VERSION, Manifest, family, parse, sourced
from .outcome import Stop, failed

if TYPE_CHECKING:
    from .lock import RunLock

CONTAINER = "platform-runs"
LOCK = "lock"
MANIFEST = "manifest.json"
BEHIND = "behind.json"
UNLOCKED = "unlocked.json"
EARLIER_CHANGE = "change.json"
SCHEMA_VERSION = 1
# The schema of `manifest.json`, which lists manifests, and how many it keeps.
MANIFESTS_SCHEMA = 2
KEPT = 50
# How many times a write of `manifest.json` is tried while others write it.
WRITE_TRIES = 5
ACCOUNT = re.compile(
    r"/subscriptions/([0-9a-fA-F-]{36})/resourceGroups/([^/]+)"
    r"/providers/Microsoft\.Storage/storageAccounts/([a-z0-9]{3,24})"
)
JSON = "application/json"


@dataclass(frozen=True)
class Stored:
    """A stored manifest: its name, as commands name it, the manifest, and the ref each template
    `--source` named was taken from."""

    name: str
    manifest: Manifest
    refs: dict[str, str]


def _entries(found: Response | None) -> list[dict]:
    """The entries of `manifest.json` as read, each `{"name", "manifest", "refs"?}`; none when
    there is none or it doesn't read."""
    try:
        document = json.loads(found.body) if found is not None else None
    except ValueError:
        return []
    if not isinstance(document, dict):
        return []
    if document.get("schema_version") == SCHEMA_VERSION:
        name = document.get("name")
        entries = [
            {
                "name": name if isinstance(name, str) else MANIFEST,
                "manifest": document.get("manifest"),
            }
        ]
    elif document.get("schema_version") == MANIFESTS_SCHEMA:
        entries = document.get("manifests") or []
    else:
        return []
    return [
        item
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and isinstance(item.get("manifest"), str)
        and isinstance(item.get("refs") or {}, dict)
    ]


def _sources_of(entry: dict) -> tuple[str, dict] | None:
    """A stored entry's Platform Version and sources, read raw; None when they don't read."""
    try:
        document = json.loads(entry["manifest"])
    except ValueError:
        return None
    version = document.get("platform_version") if isinstance(document, dict) else None
    sources = document.get("sources") if isinstance(document, dict) else None
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        return None
    return (version, sources) if isinstance(sources, dict) else None


@dataclass(frozen=True)
class Location:
    """The state account and the Platform Instance it belongs to."""

    instance: str
    tenant: str
    subscription: str
    group: str
    account: str

    @property
    def account_id(self) -> str:
        return (
            f"/subscriptions/{self.subscription}/resourceGroups/{self.group}"
            f"/providers/Microsoft.Storage/storageAccounts/{self.account}"
        )

    @property
    def metadata(self) -> dict[str, str]:
        return {
            "platform_key": self.instance,
            "platform_tenant_id": self.tenant,
            "platform_subscription_id": self.subscription,
        }


def location(instance: Instance) -> Location:
    """The state account every mapped repository's `config/<component>/component_setup.json`
    names, with its tenant: they must agree, and name this instance."""
    found: dict[tuple[str, str, str, str], list[str]] = {}
    for mapped in instance.components.values():
        for path in sorted(mapped.path.glob("config/*/component_setup.json")):
            shown = f"{mapped.stored}/{path.relative_to(mapped.path).as_posix()}"
            try:
                setup = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pointer = setup.get("state_storage_account_id") if isinstance(setup, dict) else None
            tenant = setup.get("tenant_id") if isinstance(setup, dict) else None
            if not isinstance(pointer, str) or not isinstance(tenant, str):
                continue
            match = ACCOUNT.fullmatch(pointer)
            if match is None:
                raise failed(
                    f"{shown}'s state_storage_account_id isn't a storage account's resource ID."
                )
            key = setup.get("platform_instance_key")
            if key not in (None, instance.key):
                raise failed(
                    f"{shown} belongs to Platform Instance {key}, and the map names {instance.key}."
                )
            found.setdefault((tenant.lower(), match[1].lower(), match[2], match[3]), []).append(
                shown
            )
    if not found:
        raise failed(
            "No mapped repository's config/<component>/component_setup.json names the instance's state "
            "storage account, its state_storage_account_id, which holds the instance's shared state."
        )
    if len(found) > 1:
        shown = "; ".join(
            f"{', '.join(files)} name {account}" for (*_, account), files in found.items()
        )
        raise failed(f"The components name different state storage accounts: {shown}.")
    (tenant, subscription, group, account), _ = next(iter(found.items()))
    return Location(instance.key, tenant, subscription, group, account)


class Shared:
    """The instance's shared state. ``lock`` is the run lock while this command holds it: only
    then is `behind.json` written."""

    def __init__(self, found: Location, container: blobs.Container):
        self.location = found
        self.container = container
        self.lock: RunLock | None = None

    @classmethod
    def of(cls, instance: Instance) -> Shared:
        return cls.at(location(instance))

    @classmethod
    def at(cls, found: Location) -> Shared:
        return cls(found, blobs.Container(found.account, CONTAINER, blobs.Token(found.tenant)))

    @property
    def creation(self) -> str:
        """The command that creates the container with the instance's metadata, as the initial
        deployment does."""
        found = self.location
        metadata = " ".join(f"{key}={value}" for key, value in found.metadata.items())
        return (
            f"az storage container create --name {CONTAINER} --account-name {found.account} "
            f"--auth-mode login --metadata {metadata}"
        )

    @property
    def where(self) -> str:
        account = self.location.account
        return f"the instance's shared state, container {CONTAINER} in storage account {account}"

    def unavailable(self, error: BlobError, doing: str) -> Stop:
        """A failed call as the command's stop.

        One that got no answer has the reason `unanswered`, so a caller can check whether the
        account exists at all.
        """
        said = error.describe().rstrip(".")
        if error.status is None:
            return Stop(
                "failed",
                f"Couldn't {doing} {self.where}: {said}. Work from inside the instance's network.",
                reason="unanswered",
            )
        return failed(f"Couldn't {doing} {self.where}: {said}.")

    def account_exists(self) -> bool:
        """Whether the state account exists, asking Azure Resource Manager, which answers from
        anywhere.
        """
        found = processes.run(
            "az",
            "storage",
            "account",
            "show",
            "--ids",
            self.location.account_id,
            "--query",
            "id",
            "--output",
            "tsv",
            "--only-show-errors",
            check=False,
            timeout=blobs.TOKEN_SECONDS,
        )
        if found.ok:
            return True
        if any(code in found.stderr for code in ("ResourceNotFound", "ResourceGroupNotFound")):
            return False
        raise failed(
            f"Couldn't tell whether storage account {self.location.account}, which holds the instance's "
            f"shared state, exists: {found.first_error_line()}"
        )

    def reachable(self, seconds: float) -> bool:
        """Whether the account answers one request within ``seconds``, whatever it answers."""
        try:
            self.container.request("GET", query={"restype": "container"}, timeout=seconds)
        except BlobError as error:
            return error.status is not None
        return True

    def ready(self) -> bool:
        """Whether the container is there; one another Platform Instance's metadata names is
        refused."""
        try:
            metadata = self.container.metadata()
        except BlobError as error:
            raise self.unavailable(error, "reach") from None
        if metadata is None:
            return False
        if any(metadata.get(key) != value for key, value in self.location.metadata.items()):
            owner = metadata.get("platform_key") or "no Platform Instance"
            raise failed(
                f"Container {CONTAINER} in storage account {self.location.account} belongs to {owner}, and "
                f"the map names {self.location.instance}; nothing has changed."
            )
        return True

    def create(self) -> None:
        """Create the container with the instance's metadata, as the initial deployment ends; one
        that's there already is left as it is."""
        try:
            self.container.create(self.location.metadata)
        except BlobError as error:
            raise self.unavailable(error, "create") from None

    # The change dp-instance 8.0.0 recorded ------------------------------------------------

    def earlier_change(self) -> dict | None:
        """The open change dp-instance 8.0.0 recorded; None when there is none, or it doesn't
        read as one."""
        try:
            found = self.container.get(EARLIER_CHANGE)
        except BlobError as error:
            raise self.unavailable(error, "read") from None
        try:
            document = json.loads(found.body) if found is not None else None
        except ValueError:
            return None
        change = document.get("change") if isinstance(document, dict) else None
        return change if isinstance(change, dict) else None

    def drop_earlier_change(self) -> None:
        """Remove the change dp-instance 8.0.0 recorded once it has ended. Any command that finds
        it ended may, lock or none: removing it twice changes nothing."""
        try:
            self.container.delete(EARLIER_CHANGE)
        except BlobError as error:
            raise self.unavailable(error, "write") from None

    # The manifests no published release holds ----------------------------------------------

    def manifests(self) -> list[Stored]:
        """Each stored manifest, oldest first; none when there are none or they can't be read,
        which never stops a command. A record at schema 1 is one manifest, with no refs."""
        try:
            found = self.container.get(MANIFEST)
        except BlobError:
            return []
        stored = []
        for entry in _entries(found):
            try:
                manifest = parse(entry["manifest"], entry["name"])
            except Stop:
                continue
            stored.append(Stored(entry["name"], manifest, dict(entry.get("refs") or {})))
        return stored

    def add_manifest(
        self,
        manifest: Manifest,
        refs: Mapping[str, str] | None,
        start_family: tuple[int, int],
        keep: Collection[Stored],
    ) -> None:
        """Store a manifest no published release holds, which `main` is on once its pull requests
        merge, with the ref each sourced template was named by. It drops each entry of an older
        family than ``start_family`` and the one with the same sources, then the oldest past the
        newest `KEPT`, but never one of ``keep``, the entries `main` is read from now. Two writers
        at once each keep the other's entry: a write holds only while the record is as read, and
        is tried again when it isn't."""
        name = manifest.origin if sourced(manifest.origin) else Path(manifest.origin).name
        entry = {"name": name, "manifest": manifest.text, **({"refs": dict(refs)} if refs else {})}
        held_now = {(item.name, item.manifest.text) for item in keep}

        def kept(entries: list[dict]) -> list[dict] | None:
            listed = [
                item
                for item in entries
                if (item["name"], item["manifest"]) in held_now
                or (
                    (found := _sources_of(item)) is not None
                    and family(found[0]) >= start_family
                    and found[1] != manifest.sources
                )
            ]
            listed.append(entry)
            excess = len(listed) - KEPT
            pruned = []
            for item in listed:
                if (
                    excess > 0
                    and item is not entry
                    and (item["name"], item["manifest"]) not in held_now
                ):
                    excess -= 1
                    continue
                pruned.append(item)
            return pruned

        self._rewrite(kept)

    def remove_manifest(self, name: str) -> None:
        """Remove each stored manifest of ``name``, as a join that failed does."""

        def kept(entries: list[dict]) -> list[dict] | None:
            held = [item for item in entries if item["name"] != name]
            return held if len(held) < len(entries) else None

        self._rewrite(kept)

    def _rewrite(self, change: Callable[[list[dict]], list[dict] | None]) -> None:
        """Write the stored manifests as ``change`` makes them from those read, only while the
        record is as read; nothing when it gives None."""
        for _ in range(WRITE_TRIES):
            try:
                found = self.container.get(MANIFEST)
            except BlobError as error:
                raise self.unavailable(error, "read") from None
            entries = change(_entries(found))
            if entries is None:
                return
            document = {"schema_version": MANIFESTS_SCHEMA, "manifests": entries}
            body = (json.dumps(document, indent=2) + "\n").encode()
            try:
                self.container.put(
                    MANIFEST,
                    body,
                    JSON,
                    etag=found.header("etag") if found is not None else None,
                    new=found is None,
                )
                return
            except BlobError as error:
                if error.status not in (409, 412):
                    raise self.unavailable(error, "write") from None
        raise failed(
            f"Couldn't write {MANIFEST} in {self.where}: it changed on each of {WRITE_TRIES} tries."
        )

    # The components behind an output that changed ----------------------------------------

    def behind(self) -> dict[str, list[str]]:
        """Each component an `apply --component` left behind, with the outputs it reads that
        changed, each as `<component>/<name>`; none when nothing is recorded, or the record
        doesn't read."""
        try:
            found = self.container.get(BEHIND)
        except BlobError as error:
            raise self.unavailable(error, "read") from None
        try:
            document = json.loads(found.body) if found is not None else {}
        except ValueError:
            return {}
        behind = document.get("behind") if isinstance(document, dict) else None
        if not isinstance(behind, dict) or document.get("schema_version") != SCHEMA_VERSION:
            return {}
        return {
            key: [str(name) for name in names]
            for key, names in behind.items()
            if isinstance(names, list)
        }

    def record_behind(self, behind: dict[str, list[str]]) -> None:
        """Record the components behind an output that changed, or with none remove the record,
        while this command holds the run lock."""
        document = {"schema_version": SCHEMA_VERSION, "behind": behind}
        try:
            self._checked()
            if behind:
                body = json.dumps(document, indent=2) + "\n"
                self.container.put(BEHIND, body.encode(), JSON)
            else:
                self.container.delete(BEHIND)
        except BlobError as error:
            raise self.unavailable(error, "write") from None

    def _checked(self) -> None:
        """Before each write, get a token and then check that the run lock is still held.

        The token comes first, so time the Azure CLI takes to issue it can't pass unchecked.
        """
        self.container.token.value()
        # Only a command holding the run lock writes.
        assert self.lock is not None
        self.lock.check()

    def note_unlock(self, run: str, note: dict) -> None:
        """Add who cleared the run lock to the run's record, `runs/<run>/unlocked.json`."""
        name = f"runs/{run}/{UNLOCKED}"
        try:
            found = self.container.get(name)
            notes = json.loads(found.body).get("unlocks", []) if found is not None else []
            body = (
                json.dumps({"schema_version": SCHEMA_VERSION, "unlocks": [*notes, note]}, indent=2)
                + "\n"
            )
            self.container.put(
                name,
                body.encode(),
                JSON,
                etag=found.header("etag") if found is not None else None,
                new=found is None,
            )
        except (BlobError, ValueError, AttributeError) as error:
            shown = error.describe() if isinstance(error, BlobError) else "it doesn't read"
            raise failed(
                f"The run lock is cleared, but run {run}'s record of it couldn't be written: {shown}."
            ) from None
