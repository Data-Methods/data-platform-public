"""The instance's shared state: the `platform-runs` container in its Terraform state account.

`initial-deployment apply` creates the container. dp-instance alone writes it; Terraform never
manages it. Only what every workstation needs is here, each document written while its command
holds the run lock. A run's full record stays on the workstation that walks it, in
`.dp-instance/runs/<run>/`.

    lock                      the run lock: a blob lease, and while it's held, who holds it
    change.json               the instance's open change, which `prepare` recorded, if it has one
    runs/<run>/               a run record's `run.json` and `log.txt`, uploaded once as each
                              command that keeps it ends, and read by nothing
    runs/<run>/unlocked.json  who cleared the run lock the run held, and when

The container's metadata names the Platform Instance, as Component Outputs' does, so another
instance's container is refused. Files that earlier dp-instance versions left here are left
alone, except those an apply deletes (`forget_retired`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import blobs, processes
from .blobs import BlobError
from .instance import Instance
from .outcome import Stop, failed
from .record import Record, now

if TYPE_CHECKING:
    from .lock import RunLock

CONTAINER = "platform-runs"
LOCK = "lock"
CHANGE = "change.json"
# What earlier dp-instance versions kept for a stopped apply, which an apply deletes: the
# documents, and the folder of handoff documents.
RETIRED = ("unfinished.json", "step-hashes.json", "handoff-pages.json")
RETIRED_FOLDER = "handoffs/"
RUNS = "runs/"
UNLOCKED = "unlocked.json"
SCHEMA_VERSION = 1
# The open change's schema written, and the schemas read; schema 1 also held a preview, which
# nothing reads.
CHANGE_SCHEMA = 2
CHANGE_SCHEMAS = (1, 2)
ACCOUNT = re.compile(
    r"/subscriptions/([0-9a-fA-F-]{36})/resourceGroups/([^/]+)"
    r"/providers/Microsoft\.Storage/storageAccounts/([a-z0-9]{3,24})"
)
JSON = "application/json"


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
    then is a document written."""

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

    # The open change ---------------------------------------------------------------------

    def change(self) -> dict | None:
        """The instance's open change, as `prepare` last recorded it; None when there is none."""
        try:
            found = self.container.get(CHANGE)
        except BlobError as error:
            raise self.unavailable(error, "read") from None
        try:
            document = json.loads(found.body) if found is not None else {}
        except ValueError:
            raise failed(f"{CHANGE} in {self.where} isn't a change dp-instance reads.") from None
        change = document.get("change") if isinstance(document, dict) else None
        if isinstance(document, dict) and document.get("schema_version", 1) not in CHANGE_SCHEMAS:
            raise Stop(
                "failed",
                f"{CHANGE} in {self.where} is at a schema this dp-instance doesn't read. Run "
                "`dp-instance self update`.",
            )
        return change if isinstance(change, dict) else None

    def record_change(self, change: dict | None) -> None:
        """Record the instance's open change, or that it has none, while this command holds the run
        lock."""
        body = json.dumps({"schema_version": CHANGE_SCHEMA, "change": change}, indent=2) + "\n"
        try:
            self._checked()
            self.container.put(CHANGE, body.encode(), JSON)
        except BlobError as error:
            raise self.unavailable(error, "write") from None

    # What earlier versions kept ----------------------------------------------------------

    def forget_retired(self) -> None:
        """Delete what earlier dp-instance versions kept for a stopped apply; nothing reads it."""
        try:
            names = [*RETIRED, *self.container.names(RETIRED_FOLDER)]
            self._checked()
            for name in names:
                self.container.delete(name)
        except BlobError as error:
            raise self.unavailable(error, "write") from None

    # A run's record ----------------------------------------------------------------------

    def _checked(self) -> None:
        """Before each write, get a token and then check that the run lock is still held.

        The token comes first, so time the Azure CLI takes to issue it can't pass unchecked.
        """
        self.container.token.value()
        # Only a command holding the run lock writes.
        assert self.lock is not None
        self.lock.check()

    def keep(self, record: Record) -> None:
        """Upload a run's `run.json` and `log.txt` as its command ends; nothing reads them back.

        This is best effort: an upload that fails is noted in the run's log on this workstation,
        and changes nothing else.
        """
        prefix = f"{RUNS}{record.id}/"
        try:
            log = record.log_path.read_bytes() if record.log_path.is_file() else b""
            self.container.put(f"{prefix}log.txt", log, "text/plain; charset=utf-8", timeout=120)
            self.container.put(f"{prefix}run.json", (record.folder / "run.json").read_bytes(), JSON)
        except (BlobError, Stop, OSError) as error:
            said = error.describe() if isinstance(error, BlobError) else str(error)
            try:
                with record.log_path.open("a", encoding="utf-8") as stream:
                    stream.write(
                        f"== {now()} the run's log and record weren't uploaded to {self.where}: {said}\n"
                    )
            except OSError:
                pass

    def note_unlock(self, run: str, note: dict) -> None:
        """Add who cleared the run lock to the run's record, `runs/<run>/unlocked.json`."""
        name = f"{RUNS}{run}/{UNLOCKED}"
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
