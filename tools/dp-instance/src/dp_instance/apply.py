"""`dp-instance apply`: the platform brought to `main`, as merged on GitHub.

It works in its own copies in `.dp-instance/apply/`, each at `origin/main`, or at the checkout's
`main` for a repository GitHub doesn't have yet. It first plans every step, saving each deploy
step's plan, and applies nothing if that plan ends in error. Then it shows what will change,
asks, and applies each step with its saved plan (`walk.applying`).

However it ends, no saved plan is left in the run's folder, nor one an earlier apply left,
because each holds state and sensitive values. It applies the recorded change once each of its
pull requests is merged into the `main` it fetched, and goes on beside one none of whose are. An
apply that finishes clears the change it applied, never the local change; one of it that stops
says how under it, and the next apply clears that.
"""

from __future__ import annotations

import json
from pathlib import Path

from rich.text import Text

from . import applied, installed, places, running, runs, targets
from .components import Log
from .manifest import Manifest, published, version_key
from .outcome import CHANGES, ERROR, Result, Stop
from .record import Record, now, runs_folder
from .session import Session
from .walk.applying import Applying
from .walk.planning import Planning, discard_saved, end


def check_names_every_repository(session: Session, manifest: Manifest) -> None:
    """Stop when a mapped repository's template isn't in the release `main` records.

    A run never leaves a repository out. When a later published release includes it, preparing
    the next release is the next step.
    """
    unnamed = sorted(key for key in session.instance.components if manifest.repository(key) is None)
    if not unnamed:
        return
    stable = published(manifest.origin)
    release = f"{'' if stable else 'candidate '}Platform {manifest.platform_version}"
    later = "A later Platform Version" if stable else "A later candidate"
    templates, it, they = (
        ("template", "it", "it") if len(unnamed) == 1 else ("templates", "them", "they")
    )
    including = [
        version
        for version, document in (session.releases.documents() if stable else [])
        if version_key(version) > version_key(manifest.platform_version)
        and isinstance(document.get("sources"), dict)
        and any(key in document["sources"] for key in unnamed)
    ]
    upcoming = (
        targets.next_release(session.releases, manifest.platform_version) if including else None
    )
    upgrade = targets.upgrade_said(session.releases, upcoming) if upcoming is not None else ""
    raise Stop(
        "failed",
        f"{release}, which this instance's main records, doesn't include the {templates} of "
        f"{', '.join(unnamed)}, which the map holds; nothing has changed. {later} that includes {it} "
        f"deploys {it}; until then, {they} can't be applied.{upgrade}",
        reason="not-in-release",
        unnamed=unnamed,
    )


def refuse_older(session: Session, manifest: Manifest, found: dict | None, applies: bool) -> None:
    """Refuse `main` at a release this dp-instance upgrades from.

    The recorded upgrade, while `main` doesn't hold it, takes the instance from it once its pull
    requests are merged; otherwise the upgrade comes first.
    """
    if not manifest.older:
        return
    if found is None or applies or found.get("kind") != "upgrade":
        raise targets.older(manifest, session.releases)
    raise Stop(
        "failed",
        f"{found['title']} isn't merged yet, and this dp-instance doesn't run Platform "
        f"{manifest.platform_version}, which main records. Merge its pull requests, then run "
        "dp-instance apply. Nothing has changed.",
        reason=targets.OLDER_RELEASE,
    )


def refuse(
    session: Session, copies: dict[str, Path], mains: dict[str, str]
) -> tuple[dict | None, bool]:
    """The recorded change, and whether this apply applies it: each of its pull requests merged
    into the `main` just fetched. One `main` holds only in part is refused."""
    found, states = runs.settled(session, *runs.open_change(session))
    if runs.partly_merged(found, states):
        raise runs.refuse_partly_merged(found, states, "dp-instance apply")
    if found is None:
        return None, False
    commits = runs.merge_commits(session.instance.root, found, states)
    into = runs.merged_into(found, commits, copies, mains)
    if all(into.values()):
        return found, True
    if not any(into.values()):
        return found, False
    requests = found.get("pull_requests") or []
    merged = [item["repository"] for item in requests if into[item["url"]]]
    rest = [item["repository"] for item in requests if not into[item["url"]]]
    raise Stop(
        "failed",
        f"{found['title']} is partly merged: {', '.join(merged)} merged, {', '.join(rest)} not "
        "in the main this apply fetched. Merge any still open in GitHub, then run dp-instance "
        "apply again. Nothing has changed.",
        reason="not-in-main",
    )


def _beside(found: dict) -> list[Text]:
    """The recorded change, which this apply doesn't apply: its title and pull requests."""
    return [
        Text(found.get("title") or ""),
        *(Text(f"- {item['url']}") for item in found.get("pull_requests") or []),
    ]


def apply(session: Session) -> Result:
    instance, screen = session.instance, session.screen
    screen.reading("Reading the instance's repositories")
    commits, copies = places.mains(instance)
    change, applies = refuse(session, copies, commits)
    given = tuple(session.candidates())
    manifest = targets.manifest_of(instance, session.releases, places.records(copies), given=given)
    refuse_older(session, manifest, change, applies)
    targets.refuse_below(manifest)
    check_names_every_repository(session, manifest)
    record = Record.new(
        runs_folder(instance.state),
        "apply",
        None,
        f"apply: Platform {manifest.platform_version}, main",
        manifest_origin=manifest.origin,
        applies=change.get("run") if change is not None and applies else None,
        main=commits,
        started_by={**session.operator, "at": now()},
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    # An apply cut off before its `finally` ran, as by a power cut, can leave its saved plans.
    for run_folder in runs_folder(instance.state).glob("*/"):
        discard_saved(run_folder)
    session.name(record)
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, manifest, copies, Log(record.log_path))
    runs_now = running.said(instance, session.releases, manifest, outputs, copies, given)
    screen.header(
        instance.key,
        runs_now,
        works_on=running.works_on("Applying main", targets.title(manifest), runs_now),
    )
    merged = running.merged(instance, manifest, outputs, copies, commits)
    screen.section(running.MERGED, merged.lines())
    if change is not None and not applies:
        screen.section(f"Change ({runs.OPEN}), not in this apply:", _beside(change))
    screen.run_record(session.relative(record.folder) + "/")
    screen.emit(
        {
            "event": "run",
            "run": record.id,
            "kind": "apply",
            "goal": record.data["goal"],
            "main": commits,
        }
    )

    # The line under the change: an earlier apply's stop is cleared, and this one's written when
    # its walk stops, while the change is what it applies.
    kept = {key: value for key, value in (change or {}).items() if key != runs.STOPPED}
    if change is not None and runs.STOPPED in change:
        session.connect().record_change(kept)

    def stopped(line: str) -> None:
        session.connect().record_change({**kept, runs.STOPPED: line})

    def finish() -> None:
        """Clear the recorded change once this apply applied it; the local change stays."""
        if applies:
            session.connect().record_change(None)

    try:
        places.tidy(instance, screen.note)
        session.connect().forget_retired()
        planning = Planning(session, record, manifest, copies, saving=True, outputs=outputs)
        graph = planning.graph(planning.declarations())
        planning.open()
        found = planning.run(graph)
        summary = {
            "run": record.id,
            "dp_instance": installed.version(),
            "at": now(),
            "platform_version": manifest.platform_version,
            "main": commits,
            "status": ERROR if any(item.status == ERROR for item in found) else CHANGES,
            "steps": [planning.described(item) for item in found],
            "handoffs": planning.files(found),
            **merged.describe(),
        }
        record.file("plan.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        walk = Applying(
            planning,
            graph,
            found,
            auto_approve=session.options.auto_approve,
            finish=finish,
            stopped=stopped if applies else None,
        )
        ending = walk.walk()
        ending.detail.update(merged.describe())
    finally:
        discard_saved(record.folder)
    return end(planning, "apply", ending, planned=False)
