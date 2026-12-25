"""`dp-instance plan`: every step of every component planned, changing nothing on the platform.

It plans `main` as GitHub holds it; with `--to` or `--source` the target `prepare` builds, built
here (`preparing`) and pushed nowhere; with `--branch` that branch in each repository that has it,
every other repository at `main`. It reads branches from GitHub, never from a checkout, and works
in a set of copies in `.dp-instance/plan/` that it holds alone while it runs, each fetched once
before any step runs: a plan takes no run lock, so two plans of one instance may run at once.

The screen shows the plan's report, as the apply's question shows it, without the question
(`Planning.report`), then any step in error. `plan.json` keeps the report. Only `--update-prs`
writes it, in your comment on each open pull request of the target or branch, and only while
each holds exactly what was planned.

`--step` plans one step alone, named as a plan prints it or by its name alone when only one step
has it, and
`--component` one component's steps alone (`one_component`).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import (
    active,
    applied,
    branches,
    github,
    gitops,
    installed,
    one_component,
    places,
    running,
    targets,
    template_sources,
)
from .active import Held, Standing
from .components import Log
from .description import comment as plan_comment
from .manifest import Manifest
from .outcome import ERROR, Result, Stop
from .preparing import Preparing, branch_refs, build
from .record import Record, now, runs_folder
from .session import Session
from .walk.plan_pass import step_name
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
    # Each template the target takes at a source, which its plan comment lists.
    sources: tuple[str, ...] = ()

    def describe(self) -> dict:
        return {"branch": self.branch, "commits": self.commits, "change": list(self.change)}


def no_branch(branch: str, command: str) -> Stop:
    return Stop(
        "failed",
        f"No mapped repository has a branch {branch} on GitHub. dp-instance reads branches from "
        f"GitHub, never a checkout: push it, then run `{command}` again. Nothing has changed.",
        reason="no-branch",
    )


def fetched(session: Session, kind: str) -> tuple[dict[str, str], dict[str, Path]]:
    """Each repository's `main`, fetched once into the plan's copy of it, and the copy."""
    return session.mains(kind)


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
        places.checkout(copy, commits[name], LOCAL if commits[name] != mains[name] else "main")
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
    copies: Mapping[str, Path],
) -> tuple[Manifest, dict[str, Held], Standing]:
    """The target `--to` or `--source` names, as `prepare` reads it, with the records `main` holds
    and where they stand."""
    releases = session.releases
    held = active.on_main(copies)
    standing = active.standing(held.values(), releases)
    aimed = targets.target(releases, to) if to is not None else None
    start = targets.start(standing, aimed, held)
    if named:
        on = active.manifest(held, start)
        aimed = template_sources.on_sources(session.instance, on, places.records(copies), named)
    assert aimed is not None
    target = aimed
    targets.check_next_stop(start, releases, target)
    return target, held, standing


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
) -> tuple[list[dict], dict[str, str]]:
    """The open pull request of the target's branch in each repository it builds, each holding
    the files built, and the pushed head of each that holds them with a person's configuration
    commits on top, which the plan reads in place of the build; a repository it doesn't build
    has none. A source's branches are those of the templates ``named`` alone."""
    root, failing, found, foreign, kept = session.instance.root, [], [], [], {}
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
            values, others = branches.split_foreign(copy, building.base[key], pushed)
            if others:
                foreign.extend(branches.foreign_said(copy, key, others))
                continue
            if (
                not values
                or gitops.cherry_pick(copy, values) is not None
                or gitops.tree(copy, gitops.head(copy)) != gitops.tree(copy, pushed)
            ):
                failing.append(f"{key} holds other files")
                continue
            places.checkout(copy, pushed, branch)
            kept[key] = pushed
        found.append({**held[0], "repository": key})
    if foreign:
        listed = "\n".join(foreign)
        raise Stop(
            "failed",
            f"GitHub's {', '.join(building.branches)} holds commits dp-instance didn't write:\n"
            f"{listed}\n\nA person commits only values under config/ to a platform- branch. Move "
            "the listed commits to a branch of your own and remove them from the platform- branch, "
            f"then run `dp-instance prepare {option} --open-prs`. Nothing written.",
            reason="foreign-commit",
        )
    if failing:
        raise _not_as_planned(failing, f"Run `dp-instance prepare {option} --open-prs`")
    return found, kept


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
                report,
                merged,
                planned.said,
                command,
                urls,
                item["url"],
                lines,
                notes,
                planned.sources,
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
    with places.own_set(session.instance, places.PLAN) as kind:
        return _plan(
            session,
            kind,
            step,
            to=to,
            sources=sources,
            branch=branch,
            update_prs=update_prs,
            component=component,
        )


def _plan(
    session: Session,
    kind: str,
    step: str | None,
    *,
    to: str | None,
    sources: Mapping[str, str] | None,
    branch: str | None,
    update_prs: bool,
    component: str | None,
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
    if to == targets.MAIN:
        to, sources = None, targets.at_main(instance.components)
    command = " ".join(item for item in (COMMAND, option) if item)
    if option:
        github.check_signed_in(
            instance.root, [mapped.remote for mapped in instance.components.values()]
        )
    with screen.busy("Fetching each repository"):
        mains, copies = fetched(session, kind)
    target = None
    if to is not None or sources:
        # It builds the target, which commits.
        gitops.check_identity(copies.values())
        with screen.busy("Reading the target"):
            target, held, standing = target_of(session, to, sources, copies)
    planned = on_branch(mains, copies, branch, command)
    if target is not None:
        manifest = target
    else:
        manifest, on = targets.on_main(active.on_main(planned.copies), session.releases)
        targets.refuse_older(session.releases, on)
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
    session.name(record)
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    pulls: list[dict] = []
    notes: list[str] = []
    if target is not None:
        building = build(
            session, record, target, copies, mains, held, standing, refs=branch_refs(sources)
        )
        built = building.built()
        kept: dict[str, str] = {}
        if update_prs:
            pulls, kept = built_pulls(session, building, built, option, sources)
        commits = {**mains, **built, **kept}
        planned = Subject(
            targets.release(target),
            None,
            commits,
            copies,
            mains,
            tuple(built),
            tuple(targets.sources(target)),
        )
    else:
        notes = behind_notes(session, planned) if branch is not None else []
        if update_prs:
            pulls = branch_pulls(session, planned)
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, planned.copies, Log(record.log_path))
    merged = running.merged(instance, outputs, planned.copies, planned.mains)
    record.data["planned"] = planned.describe()
    record.save()
    planning = Planning(session, record, manifest, planned.copies, outputs=outputs)
    runs_now = running.said(instance, session.releases, outputs, planned.copies)
    screen.header(
        instance.key,
        runs_now,
        # A target's heading names its release already.
        works_on=f"Planning {targets.release(target)}"
        if target is not None
        else running.works_on(f"Planning {planned.said}", manifest, runs_now),
        listed=targets.sources(manifest),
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
            f"Plans {step_name(0, step)} alone, as things stand, whatever the steps it depends on "
            "would change."
        )
        planning.open()
        found = [planning.alone(node)]
    else:
        at: dict[str, str | None] = {}
        if component is not None:
            one_component.check_named(component, planning.repositories)
            _, at = applied.checked(outputs, set(planning.listed))
            planning.refuse_off(component)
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
