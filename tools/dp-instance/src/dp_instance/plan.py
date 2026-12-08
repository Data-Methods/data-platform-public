"""`dp-instance plan`: every step of every component planned, changing nothing on the platform.

It plans `main` as GitHub holds it; with `--to` or `--source` the target `prepare` builds, built
here (`preparing`) and pushed nowhere; with `--branch` that branch in each repository that has it,
every other repository at `main`. It reads branches from GitHub, never from a checkout, and works
in its own copies in `.dp-instance/plan/`, each fetched once before any step runs.

The screen shows the plan's report, as the apply's question shows it, without the question
(`Planning.report`), then any step in error. `plan.json` keeps the report. Only `--update-prs`
writes it, in your comment on each open pull request of the target or branch, and only while
each holds exactly what was planned.

`--step` plans one step alone, named in full or by its name alone when only one step has it, and
`--component` one component's steps alone (`one_component`).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import (
    applied,
    branches,
    github,
    gitops,
    installed,
    one_component,
    places,
    running,
    runs,
    targets,
    template_sources,
)
from .components import Log
from .description import comment as plan_comment
from .instance import SourceRecord
from .manifest import Manifest, version_key
from .outcome import ERROR, Result, Stop, failed
from .preparing import Preparing, build, carried
from .record import Record, now, runs_folder
from .session import Session
from .walk.planning import Ending, Planning, end, planned_ending

COMMAND = "dp-instance plan"
# The local branch a copy checks a commit out on when it isn't `main`'s, which collides with no
# branch name, such as `main/x`, or `feature` after `feature/x`.
LOCAL = "dp-instance-planned"


@dataclass
class Subject:
    """What a plan reads: `main`, a branch in place of it, or a target built over it, each
    repository's commit and its copy at it."""

    # What the header says it reads, as `main`, `branch tune-workers` or the target's title.
    said: str
    branch: str | None
    commits: dict[str, str]
    copies: dict[str, Path]
    # Each repository's `main`.
    mains: dict[str, str]
    # Each repository read at another commit than `main`.
    change: tuple[str, ...] = ()

    def describe(self) -> dict:
        return {"branch": self.branch, "commits": self.commits, "change": list(self.change)}


def no_branch(branch: str, command: str) -> Stop:
    return Stop(
        "failed",
        f"No mapped repository has a branch {branch} on GitHub. dp-instance reads branches from "
        f"GitHub, never a checkout: push it, then run `{command}` again. Nothing has changed.",
        reason="no-branch",
    )


def fetched(session: Session) -> tuple[dict[str, str], dict[str, Path]]:
    """Each repository's `main`, fetched once into its plan copy, and the copy."""
    return places.mains(session.instance, places.PLAN)


def on_branch(
    mains: dict[str, str], copies: dict[str, Path], branch: str | None, command: str
) -> Subject:
    """Bring each copy to `main`, or ``branch`` as the copies fetched it from GitHub in each
    repository that has it, every other at `main`."""
    commits = dict(mains)
    if branch is not None:
        found = gitops.branches(copies, branch)
        if not found:
            raise no_branch(branch, command)
        commits.update(found)
    for name, copy in copies.items():
        try:
            places.checkout(copy, commits[name], LOCAL if commits[name] != mains[name] else "main")
        except places.Missing as missing:
            raise failed(f"{missing}; nothing has changed.") from None
    change = tuple(name for name in commits if commits[name] != mains[name])
    return Subject(f"branch {branch}" if branch else "main", branch, commits, copies, mains, change)


def behind_notes(session: Session, planned: Subject) -> list[str]:
    """A note for each repository whose `main` has commits the branch lacks, which the plan
    shows undone."""
    notes = []
    for key in planned.change:
        lacking = gitops.first_parents(
            planned.copies[key], planned.commits[key], planned.mains[key]
        )
        if lacking:
            commits = "1 commit" if len(lacking) == 1 else f"{len(lacking)} commits"
            notes.append(
                f"main has {commits} {planned.branch} lacks in {key}: the plan shows them undone. "
                f"Rebase {planned.branch} to plan them."
            )
    for note in notes:
        session.screen.note(note, "orange1")
    return notes


def target_of(
    session: Session,
    to: str | None,
    named: Mapping[str, str] | None,
    recorded: Mapping[str, SourceRecord],
) -> tuple[Manifest, str]:
    """The target `--to` or `--source` names, as `prepare` reads it, with the templates it
    doesn't name carried at their commits."""
    releases = session.releases
    on = targets.on_main(releases, recorded, session.stored)
    aimed = targets.target(releases, to) if to is not None else None
    if on is not None:
        start = on.platform_version
    elif aimed is not None and any(
        aimed[0].sources.get(key) == item.commit for key, item in recorded.items()
    ):
        if any(key not in aimed[0].sources for key in recorded):
            raise targets.part_merged(recorded)
        versions = [item.platform_version for item in recorded.values() if item.platform_version]
        if not versions:
            raise targets.part_merged(recorded)
        start = min(versions, key=version_key)
    else:
        raise targets.part_merged(recorded)
    if named:
        assert on is not None
        aimed = template_sources.on_sources(session.instance, on, recorded, named)
    assert aimed is not None
    target, channel = aimed
    targets.check_next_stop(start, releases, target)
    return (carried(target, on, recorded, session) if on is not None else target), channel


# The pull requests a plan writes on ----------------------------------------------------------


def _url(session: Session, key: str) -> str:
    return session.instance.components[key].remote


def _not_as_planned(failing: list[str], doing: str) -> Stop:
    return Stop(
        "failed",
        f"The pull requests don't hold what this plan built: {'; '.join(failing)}. Nothing "
        f"written. {doing}, then this plan again.",
        reason="not-as-planned",
    )


def built_pulls(
    session: Session,
    building: Preparing,
    built: Mapping[str, str],
    option: str,
    named: Collection[str] | None,
) -> list[dict]:
    """The open pull request of the target's branch in each repository it builds, each holding
    the files built; a repository it doesn't build has none. A source's branches are those of the
    templates ``named`` alone."""
    root, failing, found = session.instance.root, [], []
    for key, copy in building.copies.items():
        if named is not None and key not in named:
            continue
        branch = building.branch_of(key)
        held = github.pulls(root, _url(session, key), state="open", head=branch)
        if key not in built:
            if held:
                failing.append(f"{key} has an open pull request this target no longer changes")
            continue
        if not held:
            failing.append(f"{key} has no open pull request")
            continue
        pushed = gitops.branches({key: copy}, branch).get(key)
        if pushed is None or pushed != held[0]["head"]:
            failing.append(f"{key} holds other files")
            continue
        if gitops.tree(copy, pushed) != gitops.tree(copy, built[key]):
            failing.append(f"{key} holds other files")
            continue
        found.append({**held[0], "repository": key})
    if failing:
        raise _not_as_planned(failing, f"Run `dp-instance prepare {option} --open-prs`")
    return found


def branch_pulls(session: Session, planned: Subject) -> list[dict]:
    """The open pull request of the branch in each repository that has it, each at the commit
    planned."""
    root, branch = session.instance.root, planned.branch or ""
    failing, found = [], []
    for key in gitops.branches(planned.copies, branch):
        held = github.pulls(root, _url(session, key), state="open", head=branch)
        if not held:
            failing.append(f"{key} has no open pull request")
        elif held[0]["head"] != planned.commits[key]:
            failing.append(f"{key} holds other files")
        else:
            found.append({**held[0], "repository": key})
    if failing:
        raise _not_as_planned(failing, f"Push {branch} and open its pull requests")
    return found


def post(
    session: Session,
    record: Record,
    planned: Subject,
    pulls: list[dict],
    report: str,
    merged: running.Merged,
    command: str,
    notes: list[str],
) -> dict:
    """Write the plan in your comment on each pull request, each read again just before, and
    skipped when its head moved during the plan.

    A short window remains between that read and the write, because GitHub can't make the write
    depend on the head. A write that fails is reported in one line; what was written before it
    stays.
    """
    screen, root = session.screen, session.instance.root
    urls = [item["url"] for item in pulls]
    by_repository = {item["repository"]: item["url"] for item in pulls}
    lines = [
        f"Planned: {key} {commit[:12]} ({by_repository.get(key, 'main')})"
        for key, commit in planned.commits.items()
    ]
    written: list[str] = []
    moved: list[str] = []
    full: list[str] = []
    try:
        for item in pulls:
            now_held = github.pull_request(root, item["url"])
            if now_held["state"] != "open" or now_held["head"] != item["head"]:
                screen.note(
                    f"Not written to {item['url']}: it moved to {(now_held['head'] or '')[:7]} "
                    "during the plan.",
                    "orange1",
                )
                moved.append(item["url"])
                continue
            text = plan_comment(
                report, merged, planned.said, command, urls, item["url"], lines, notes
            )
            if text is None:
                screen.note(
                    f"Not written to {item['url']}: no room left in the comment.", "orange1"
                )
                full.append(item["url"])
                continue
            body = record.file("comments", f"{item['repository']}.md")
            body.write_bytes(text.encode("utf-8"))
            github.comment(root, item["url"], body, github.plan_comment(root, item["url"]))
            screen.note(f"Written to {item['url']}")
            written.append(item["url"])
    except Stop as stop:
        if isinstance(stop, github.SignedOut) and written:
            stop = stop.after(f"the plan is written to {', '.join(written)} only")
        screen.note(f"Not written to every pull request: {stop.message}", "orange1")
        return {"written": written, "moved": moved, "no_room": full, "post_failed": stop.message}
    return {"written": written, "moved": moved, "no_room": full}


# The command -------------------------------------------------------------------------------


def plan(
    session: Session,
    step: str | None,
    *,
    to: str | None = None,
    sources: Mapping[str, str] | None = None,
    branch: str | None = None,
    update_prs: bool = False,
    component: str | None = None,
) -> Result:
    instance, screen = session.instance, session.screen
    if sources:
        option = " ".join(f"--source {template}={ref}" for template, ref in sources.items())
    elif to is not None:
        option = f"--to {to}"
    elif branch is not None:
        option = f"--branch {branch}"
    else:
        option = ""
    command = " ".join(item for item in (COMMAND, option) if item)
    if dropped := runs.drop_earlier_prepared(instance):
        screen.note(dropped)
    if option:
        github.check_signed_in(
            instance.root, [mapped.remote for mapped in instance.components.values()]
        )
    with screen.busy("Fetching each repository"):
        mains, copies = fetched(session)
    recorded = places.records(copies)
    target = None
    if to is not None or sources:
        with screen.busy("Reading the target"):
            target, channel = target_of(session, to, sources, recorded)
    planned = on_branch(mains, copies, branch, command)
    manifest = (
        target
        if target is not None
        else targets.manifest_of(session.releases, places.records(planned.copies), session.stored)
    )
    targets.refuse_below(manifest)
    what = (
        f"the step {step} alone"
        if step
        else f"{component}'s steps alone"
        if component
        else "every step"
    )
    record = Record.new(
        runs_folder(instance.state),
        "plan",
        None,
        f"plan: {what} of {targets.title(manifest)}, read only",
        manifest_origin=manifest.origin,
        by=session.operator["who"],
        **({"command": command} if option else {}),
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    session.name(record)
    pulls: list[dict] = []
    notes: list[str] = []
    if target is not None:
        building = build(session, record, target, channel, copies, mains, recorded)
        built = building.built()
        commits = {**mains, **built}
        planned = Subject(targets.title(target), None, commits, copies, mains, tuple(built))
        if update_prs:
            pulls = built_pulls(session, building, built, option, sources)
    else:
        notes = behind_notes(session, planned) if branch is not None else []
        if update_prs:
            pulls = branch_pulls(session, planned)
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, manifest, planned.copies, Log(record.log_path))
    merged = running.merged(instance, manifest, outputs, planned.copies, planned.mains)
    record.data["planned"] = planned.describe()
    record.save()
    planning = Planning(session, record, manifest, planned.copies, outputs=outputs)
    runs_now = running.said(
        instance, session.releases, manifest, outputs, planned.copies, session.stored
    )
    doing = f"Planning {planned.said}"
    screen.header(
        instance.key,
        runs_now,
        # A target's title names its release already.
        works_on=doing
        if target is not None
        else running.works_on(doing, targets.title(manifest), runs_now),
    )
    screen.run_record(planning.relative(record.folder) + "/")
    screen.emit(
        {
            "event": "run",
            "run": record.id,
            "kind": "plan",
            "goal": record.data["goal"],
            **planned.describe(),
        }
    )
    if planned.change:
        screen.section(
            "In place of main:",
            branches.view(
                manifest,
                planned.copies,
                planned.commits,
                mains,
                {key: branch or "built" for key in planned.change},
            ),
        )
    screen.section(running.MERGED, merged.lines())
    if step:
        node = planning.node(step)
        step = node.id
        screen.note(
            f"Plans {step} alone, as things stand, whatever the steps it depends on would change."
        )
        planning.open()
        found = [planning.alone(node)]
    else:
        at: dict[str, str | None] = {}
        if component is not None:
            aggregate, at = applied.checked(outputs, set(planning.listed))
            one_component.check_named(component, planning.manifest, planning.copies, aggregate)
        graph = planning.graph(planning.declarations())
        if component is not None:
            screen.note(
                f"Plans {component}'s steps alone, against what the components it reads from "
                "have published."
            )
            behind = session.connect().behind()
            part = one_component.steps(graph, component)
            for line in one_component.warnings(graph, part, component, at, planned.mains, behind):
                screen.note(line, "orange1")
            graph = part
        elif sources:
            # A template's source plans that template's components, and those that read them.
            graph = graph.part(
                {node.id for node in graph.nodes if node.repository in planned.change}
            )
        planning.open()
        found = planning.run(graph)
    files = planning.files(found)
    ending = planned_ending(
        found, planning.relative(record.log_path), f" of {component}" if component else ""
    )
    report = planning.posted_report(found)
    written_summary = {
        "run": record.id,
        "dp_instance": installed.version(),
        "at": now(),
        "platform_version": manifest.platform_version,
        "planned": planned.describe(),
        "step": step,
        "component": component,
        "status": ending.status,
        "steps": [planning.described(item) for item in found],
        "handoffs": files,
        **merged.describe(),
        "mains": planned.mains,
        "platform": applied.state(outputs),
        "report": report,
    }
    planning.report(found)
    posts: dict = {}
    if update_prs:
        posts = post(session, record, planned, pulls, report, merged, command, notes)
        written_summary.update(posts)
        if posts["moved"]:
            ending = Ending(
                ERROR,
                f"Not written to {len(posts['moved'])} of {len(pulls)} pull requests: they moved "
                f"during the plan. Run `{command} --update-prs` again.",
                ending.left,
                ending.detail,
            )
    record.file("plan.json").write_text(
        json.dumps(written_summary, indent=2) + "\n", encoding="utf-8"
    )
    ending.detail.update(
        {
            **({"component": component} if component else {}),
            "planned": planned.describe(),
            "handoffs": files,
            **merged.describe(),
            **posts,
        }
    )
    return end(planning, "plan", ending, planned=True)
