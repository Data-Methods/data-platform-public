"""A run and its record, in `.dp-instance/runs/<run>/`.

A run is one command that keeps a record: a prepare, plan, apply, initial deployment, secret
command or preflight. Its `run.json` holds what ran, who started it, each step's ending, and
where, why and how it ended; its log, plan files and check files sit beside it. The record
stays on the workstation that ran it, and no run is resumed from it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import clock, installed
from .outcome import Stop, failed

SCHEMA_VERSION = 3
# Windows refuses to replace a file another program has open, such as a reader of the record or
# an antivirus scan of a file just written, and to open a file while it is being replaced. Either
# passes within moments, so a file action is retried for about two seconds.
REPLACE_TRIES = 20
REPLACE_WAIT = 0.1


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def outlast_a_hold[T](action: Callable[[], T], held: type[OSError] = PermissionError) -> T:
    """Do ``action``, trying again while it fails with ``held``, as Windows refuses while another
    program briefly holds its file open. A missing file isn't waited for, and the last try's
    error stands."""
    for _ in range(REPLACE_TRIES - 1):
        try:
            return action()
        except FileNotFoundError:
            raise
        except held:
            clock.sleep(REPLACE_WAIT)
    return action()


def replace(source: Path, destination: Path) -> None:
    """Replace ``destination`` with ``source``, waiting while another program briefly holds it
    open on Windows."""
    try:
        outlast_a_hold(lambda: source.replace(destination))
    except PermissionError:
        raise failed(
            f"Couldn't save {destination}: another program kept it open. Close it, then run the "
            "command again."
        ) from None


def remove(path: Path) -> None:
    """Remove ``path`` if it is there, waiting while another program briefly holds it open on
    Windows."""
    try:
        outlast_a_hold(lambda: path.unlink(missing_ok=True))
    except PermissionError:
        raise failed(
            f"Couldn't remove {path}: another program kept it open. Close it, then run the "
            "command again."
        ) from None


def read_text(path: Path) -> str:
    """The text of a file that `replace` writes, waiting out a replace under way, since Windows
    won't open the file meanwhile."""
    return outlast_a_hold(lambda: path.read_text(encoding="utf-8"))


def created(runs: Path, kind: str, target: str | None) -> Path:
    """A new run's folder, `<stamp>-<kind>[-<target>]`, or with `-2`, `-3` and on after it when
    another run took that name: created here, so two runs started in one second, such as two
    plans, which take no run lock, never share one."""
    stamp = datetime.fromtimestamp(clock.now()).strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{kind}" + (f"-{target}" if target else "")
    suffix = 1
    while True:
        folder = runs / (base if suffix == 1 else f"{base}-{suffix}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            suffix += 1


@dataclass
class Record:
    folder: Path
    data: dict = field(default_factory=dict)
    # Who runs the command; saved only in a stop, not as a field of the record.
    by: str | None = field(default=None, repr=False, compare=False)

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def kind(self) -> str:
        return self.data["kind"]

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def manifest_path(self) -> Path:
        return self.folder / "manifest.json"

    @property
    def log_path(self) -> Path:
        return self.folder / "log.txt"

    @classmethod
    def new(cls, runs: Path, kind: str, target: str | None, goal: str, **extra: Any) -> Record:
        runs.mkdir(parents=True, exist_ok=True)
        folder = created(runs, kind, target)
        name = folder.name
        record = cls(
            folder,
            {
                "schema_version": SCHEMA_VERSION,
                "id": name,
                "kind": kind,
                "target": target,
                "goal": goal,
                # The version of dp-instance that started it.
                "dp_instance": installed.version(),
                "started": now(),
                "updated": now(),
                "status": "running",
                "steps": {},
                "stop": None,
                **extra,
            },
        )
        record.save()
        return record

    @classmethod
    def load(cls, folder: Path) -> Record:
        data = json.loads(read_text(folder / "run.json"))
        if not isinstance(data, dict) or not isinstance(data.get("schema_version"), int):
            raise ValueError(f"{folder / 'run.json'} isn't a run record")
        installed.refuse_newer(data, (folder / "run.json").as_posix())
        if data["schema_version"] > SCHEMA_VERSION:
            raise Stop(
                "failed",
                f"Run {folder.name}'s record is at schema version {data['schema_version']}, which "
                "this dp-instance doesn't read: a newer dp-instance wrote it. Run "
                "`dp-instance self update`.",
            )
        return cls(folder, data)

    def save(self) -> None:
        self.data["updated"] = now()
        path = self.folder / "run.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        replace(temporary, path)

    def stop(self, status: str, reason: str, message: str, **detail: Any) -> None:
        """Save where and why the run stopped."""
        self.data["status"] = "failed" if status == "failed" else "stopped"
        self.data["stop"] = {
            "reason": reason,
            "message": message,
            "at": now(),
            **detail,
            **({"by": self.by} if self.by else {}),
        }
        self.save()

    def cut(self, stop: Stop) -> None:
        """Save that ``stop`` ended the run, or again how it says it ended, since that save may be
        what was cut short. A record the disk refuses stays as last saved."""
        with suppress(OSError, Stop):
            if self.status == "running":
                self.result(stop.ends, stop.message)
                self.stop(stop.status, stop.detail.get("reason", stop.status), stop.message)
            else:
                self.save()

    def result(self, status: str, message: str | None, **detail: Any) -> None:
        """Keep how the command ended, as its result says it, saved with the run's end."""
        self.data["result"] = {"status": status, "message": message, **detail}

    def complete(self, status: str, message: str | None, **detail: Any) -> None:
        """Save that the run is complete, with its result."""
        self.result(status, message, **detail)
        self.data["status"], self.data["stop"] = "complete", None
        self.save()

    def file(self, *parts: str) -> Path:
        path = self.folder.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


def runs_folder(state: Path) -> Path:
    return state / "runs"


def records(state: Path, kinds: tuple[str, ...] | None) -> list[Record]:
    """This workstation's runs of ``kinds``, or of every kind with None, newest first."""
    folder = runs_folder(state)
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.iterdir(), reverse=True):
        if (path / "run.json").is_file():
            try:
                record = Record.load(path)
            except (OSError, ValueError, Stop):
                continue
            if kinds is None or record.data.get("kind") in kinds:
                found.append(record)
    return found
