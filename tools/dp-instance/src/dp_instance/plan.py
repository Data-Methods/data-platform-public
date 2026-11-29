"""`dp-instance plan`: every step of every component planned, changing nothing on the platform.

It plans what it's told: the local change (`--local`), the open change (`--open`) or `origin/main`
(`--main`); with none, a terminal asks which of those there are, and a script names them and
stops. A repository outside the change is planned at `origin/main`. It works in its own copies in
`.dp-instance/plan/`, each fetched once before any step runs. A change `main` has commits since is
planned only once a terminal says so, as a script plans it, with a warning that the plan may show
them undone; its pull requests aren't updated then.

The screen shows the plan's report, as the apply's question shows it, without the question
(`Planning.report`), then any step in error. `plan.json` keeps the report as a pull request's
description holds it, so `prepare --and-open` can write it when it pushes the content planned.
Only `--update-pull-requests` posts it, and only while every open pull request is at the commit
planned. A post that fails doesn't change how the plan ends.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

from . import (
    applied,
    generated,
    github,
    gitops,
    installed,
    places,
    prepared,
    running,
    runs,
    targets,
)
from .components import Log
from .description import with_plan
from .manifest import Manifest, parse
from .outcome import NO_CHANGES, Result, Stop, failed
from .record import Record, now, runs_folder
from .screen import grouped
from .session import Session
from .walk.planning import Planning, counted, end, planned_ending

# Subject.what: which change a plan plans.
PREPARED = "prepared"
PULL_REQUESTS = "pull-requests"
MAIN = "main"
PREPARED_MANIFEST = "the local change's candidate"
# How a terminal names each, and the option that plans it.
NAMES = {PREPARED: ("The local change", "--local"), PULL_REQUESTS: ("The open change", "--open")}
NAMES[MAIN] = ("main", "--main")


@dataclass
class Subject:
    """What a plan plans: which change, each repository's commit and its copy at it."""

    what: str
    # What the header says it plans.
    said: str
    # The change's branch; None for `main`.
    branch: str | None
    commits: dict[str, str]
    copies: dict[str, Path]
    # Each repository planned at the change's commit, not at `main`.
    change: tuple[str, ...] = ()
    # The open change's open pull requests, as GitHub returned them.
    pulls: list[dict] = field(default_factory=list)
    # The Candidate Manifests the change holds, which no published release has.
    candidates: tuple[Manifest, ...] = ()
    # Each repository's `main`.
    mains: dict[str, str] = field(default_factory=dict)

    def describe(self) -> dict:
        return {
            "what": self.what,
            "branch": self.branch,
            "commits": self.commits,
            "change": list(self.change),
        }


def _prepared_commits(
    session: Session, found: prepared.Prepared, copies: dict[str, Path], mains: dict[str, str]
) -> dict[str, str]:
    """Each repository's commit of the local change that `origin/main` doesn't hold yet."""
    ahead = prepared.ahead(session.instance, found, copies, mains)
    for key, commit in found.commits.items():
        if key in copies and not places.has(copies[key], commit):
            raise failed(
                f"The local change is at commit {commit[:12]} of {key}, which its copy no longer "
                "holds. Nothing has changed."
            )
    return ahead


def _open_pulls(session: Session, change: dict) -> list[dict]:
    """The open change's open pull requests in the repositories mapped here, refusing when there
    are none."""
    instance = session.instance
    github.check_signed_in(
        instance.root, [mapped.remote for mapped in instance.components.values()]
    )
    pulls = [
        {**item, **github.pull_request(instance.root, item["url"])}
        for item in change.get("pull_requests") or []
        if item.get("repository") in instance.components
    ]
    pulls = [item for item in pulls if item["state"] == "open"]
    if not pulls:
        raise failed(
            "The instance's open change has no open pull request to plan. Nothing has changed."
            if change
            else "The instance has no open change, so there is no pull request to plan. Nothing has "
            "changed."
        )
    return pulls


def _which(
    session: Session, chosen: str | None, copies: dict[str, Path], mains: dict[str, str]
) -> str | None:
    """What to plan: the one named, else main when it's all there is, else what a terminal picks
    of those there are; None when cancelled. A script stops and names them. A local change
    `main` holds isn't one."""
    if chosen is not None:
        return chosen
    found, states = runs.open_change(session)
    here = prepared.read(session.instance)
    there = [
        *(
            [PREPARED]
            if here is not None and prepared.ahead(session.instance, here, copies, mains)
            else []
        ),
        *([PULL_REQUESTS] if found is not None and "open" in states.values() else []),
        MAIN,
    ]
    if len(there) == 1:
        return MAIN
    if not session.interactive:
        named = [
            f"`{'dp-instance plan ' if index == 0 else ''}{NAMES[name][1]}`"
            + ("" if name == MAIN else f" ({NAMES[name][0].lower()})")
            for index, name in enumerate(there)
        ]
        raise Stop(
            "failed",
            f"Name what to plan: {', '.join(named[:-1])} or {named[-1]}. Nothing has changed.",
            reason="which",
            choices=[NAMES[name][1] for name in there],
        )
    keys = {str(index): name for index, name in enumerate(there, 1)}
    answer = session.screen.menu(
        "What do you want to plan?",
        [*((key, NAMES[name][0]) for key, name in keys.items()), ("q", "cancel")],
    )
    return keys.get(answer)


def fetched(session: Session) -> tuple[dict[str, str], dict[str, Path]]:
    """Each repository's `main`, fetched once into its plan copy, and the copy."""
    instance = session.instance
    mains = {
        key: places.main_of(instance, mapped, places.PLAN)
        for key, mapped in instance.components.items()
    }
    return mains, {key: instance.own(places.PLAN, key) for key in mains}


def subject(session: Session, what: str, mains: dict[str, str], copies: dict[str, Path]) -> Subject:
    """Bring each repository's plan copy to what a plan plans."""
    instance = session.instance
    change = session.change() or {}
    pulls = _open_pulls(session, change) if what == PULL_REQUESTS else []
    candidates = tuple(session.candidates())
    found = prepared.read(instance) if what == PREPARED else None
    taken = _prepared_commits(session, found, copies, mains) if found is not None else {}
    if what == PREPARED and (found is None or not taken):
        raise failed(
            "There is no local change to plan: main holds it, or none was prepared. Nothing has changed."
        )
    commits, branch = dict(mains), None
    if found is not None:
        branch = found.branch
        said = f"Planning the {runs.LOCAL} change"
        commits.update(taken)
        if found.manifest:
            candidates = (parse(found.manifest, found.candidate or PREPARED_MANIFEST), *candidates)
    elif pulls:
        branch = change["branch"]
        said = f"Planning the {runs.OPEN} change"
        opened = {item["repository"] for item in pulls}
        commits.update(gitops.branches({key: copies[key] for key in opened}, branch))
    else:
        said = "Planning main"
    for key, copy in copies.items():
        try:
            places.checkout(
                copy, commits[key], branch if branch and commits[key] != mains[key] else "main"
            )
        except places.Missing as missing:
            raise failed(f"{missing}; nothing has changed.") from None
    change_of = tuple(key for key in commits if commits[key] != mains[key])
    return Subject(what, said, branch, commits, copies, change_of, pulls, candidates, mains)


def since(planned: Subject) -> list[tuple[str, str]]:
    """The commits of `main` the change doesn't hold, by repository, each with its subject."""
    return [
        (key, subject)
        for key in planned.change
        for _, subject in gitops.first_parents(
            planned.copies[key], planned.commits[key], planned.mains[key]
        )
    ]


def _since_said(found: list[tuple[str, str]]) -> tuple[str, list[Text]]:
    """The heading and lines naming the commits of `main` a change doesn't hold."""
    commits = "1 commit" if len(found) == 1 else f"{len(found)} commits"
    return f"main has {commits} this change doesn't:", grouped(found)


def _warned(session: Session, found: list[tuple[str, str]], what: str) -> None:
    """Say that the plan may show `main`'s commits since the change undone."""
    title, lines = _since_said(found)
    those = "that commit" if len(found) == 1 else "those commits"
    session.screen.section(
        title,
        [
            *lines,
            Text(""),
            Text(
                f"This plan may show {those} being undone. `{running.rebuilds(what != PULL_REQUESTS)}` rebuilds the change "
                "on the latest main."
            ),
        ],
        "orange1",
    )


def untaken(session: Session, planned: Subject) -> dict[str, int]:
    """Each repository whose checkout has commits that no prepare has taken, and how many."""
    found = {}
    for key, mapped in session.instance.components.items():
        copy = planned.copies[key]
        gitops.git("fetch", "--quiet", str(mapped.path), "HEAD", cwd=copy)
        commits = gitops.unmerged(copy, planned.commits[key], "FETCH_HEAD")
        ahead = len(generated.yours(copy, commits, planned.mains[key], "FETCH_HEAD"))
        if ahead:
            found[key] = ahead
    return found


# Posting the plan ----------------------------------------------------------------------


def _numbers(urls: list[str]) -> str:
    """Pull requests by their numbers, as `pull requests 918 and 919`."""
    numbers = [url.rstrip("/").rsplit("/", 1)[-1] for url in urls]
    if len(numbers) == 1:
        return f"pull request {numbers[0]}"
    return f"pull requests {', '.join(numbers[:-1])} and {numbers[-1]}"


def post(
    session: Session, record: Record, planned: Subject, report: str, merged: running.Merged
) -> dict:
    """Post the plan's report to each pull request, only while every one is at the commit planned.

    Each pull request is read again just before its description is written, and skipped if its
    head has moved. A short window remains between that read and the write, because `gh pr edit`
    can't make its write depend on the head. A post that fails is reported in one line; what was
    posted before it stays.
    """
    screen = session.screen
    differs = [
        item["url"] for item in planned.pulls if item["head"] != planned.commits[item["repository"]]
    ]
    done: list[str] = []
    full: list[str] = []
    try:
        for item in planned.pulls if not differs else ():
            key = item["repository"]
            now_held = github.pull_request(session.instance.root, item["url"])
            if now_held["state"] != "open" or now_held["head"] != planned.commits[key]:
                differs.append(item["url"])
                continue
            body = record.file("pull-requests", f"{key}.md")
            text = with_plan(now_held["body"], report, merged)
            if text is None:
                full.append(item["url"])
                continue
            body.write_bytes(text.encode("utf-8"))
            github.write_description(session.instance.root, item["url"], body)
            done.append(item["url"])
    except Stop as stop:
        screen.note(f"Not posted to every pull request: {stop.message}", "orange1")
        return {"posted": done, "differs": differs, "no_room": full, "post_failed": stop.message}
    if done:
        screen.note(f"Posted to {_numbers(done)}.")
    if differs:
        holds = "doesn't" if len(differs) == 1 else "don't"
        screen.note(f"Not posted: {_numbers(differs)} {holds} hold the commits planned.", "orange1")
    if full:
        screen.note(f"Not posted to {_numbers(full)}: no room left in the description.", "orange1")
    return {"posted": done, "differs": differs, "no_room": full}


# The command -------------------------------------------------------------------------------


def plan(
    session: Session, step: str | None, chosen: str | None, *, updating: bool = False
) -> Result:
    instance, screen = session.instance, session.screen
    with screen.busy("Fetching each repository"):
        mains, copies = fetched(session)
    what = _which(session, chosen, copies, mains)
    if what is None:
        return Result("plan", NO_CHANGES, "Nothing planned.")
    with screen.busy("Reading what it plans"):
        planned = subject(session, what, mains, copies)
        ahead = untaken(session, planned)
    behind = since(planned)
    if behind and updating:
        title, lines = _since_said(behind)
        listed = "\n".join(line.plain for line in lines)
        raise Stop(
            "failed",
            f"{title}\n{listed}\n\nIts pull requests aren't updated. `{running.rebuilds(what != PULL_REQUESTS)}` rebuilds "
            "the change on the latest main.",
            reason="behind",
        )
    if behind:
        _warned(session, behind, what)
        if session.interactive:
            answer = screen.choose([("y", "plan"), ("n", "stop")], "Plan anyway?")
            if answer != "y":
                return Result("plan", NO_CHANGES, "Nothing planned.")
    manifest = targets.manifest_of(
        instance, session.releases, places.records(planned.copies), given=planned.candidates
    )
    targets.refuse_older(manifest, session.releases)
    targets.refuse_below(manifest)
    what = f"the step {step} alone" if step else "every step"
    record = Record.new(
        runs_folder(instance.state),
        "plan",
        None,
        f"plan: {what} of Platform {manifest.platform_version}, read only",
        manifest_origin=manifest.origin,
        by=session.operator["who"],
        planned=planned.describe(),
    )
    record.manifest_path.write_text(manifest.text, encoding="utf-8")
    session.name(record)
    with screen.busy("Reading the Component Outputs"):
        outputs = applied.attempt(instance, manifest, planned.copies, Log(record.log_path))
    planning = Planning(session, record, manifest, planned.copies, outputs=outputs)
    runs_now = running.said(
        instance, session.releases, manifest, outputs, planned.copies, planned.candidates
    )
    screen.header(
        instance.key,
        runs_now,
        works_on=running.works_on(planned.said, targets.title(manifest), runs_now),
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
    merged = running.merged(instance, manifest, outputs, planned.copies, planned.mains)
    screen.section(running.MERGED, merged.lines())
    if ahead:
        commits = counted(sum(ahead.values()), "commit", "commits")
        screen.note(
            f"Not planned: {commits} of your branch that no prepare has taken, in "
            f"{', '.join(sorted(ahead))}.",
            "orange1",
        )
    if step:
        screen.note(
            f"Plans {step} alone, as things stand, whatever the steps it depends on would change."
        )
    if step:
        node = planning.node(step)
        planning.open()
        found = [planning.alone(node)]
    else:
        graph = planning.graph(planning.declarations())
        planning.open()
        found = planning.run(graph)
    files = planning.files(found)
    ending = planned_ending(found, planning.relative(record.log_path))
    report = planning.posted_report(found)
    written_summary = {
        "run": record.id,
        "dp_instance": installed.version(),
        "at": now(),
        "platform_version": manifest.platform_version,
        "planned": planned.describe(),
        "step": step,
        "status": ending.status,
        "steps": [planning.described(item) for item in found],
        "handoffs": files,
        "untaken": ahead,
        **merged.describe(),
        "behind": len(behind),
        # Read by `prepare --and-open`, which writes the report when it would plan the same.
        "trees": {
            key: gitops.tree(planned.copies[key], planned.commits[key]) for key in planned.change
        },
        "mains": planned.mains,
        "platform": applied.state(outputs),
        "report": report,
    }
    written = record.file("plan.json")
    written.write_text(json.dumps(written_summary, indent=2) + "\n", encoding="utf-8")
    if behind:
        _warned(session, behind, planned.what)
    planning.report(found)
    ending.detail.update(
        {
            "planned": planned.describe(),
            "handoffs": files,
            "untaken": ahead,
            **merged.describe(),
            "behind": len(behind),
        }
    )
    result = end(planning, "plan", ending, planned=True)
    if updating:
        posts = post(session, record, planned, report, merged)
        written_summary.update(posts)
        written.write_text(json.dumps(written_summary, indent=2) + "\n", encoding="utf-8")
        record.data["posted"] = posts
        record.save()
        result.detail.update(posts)
    return result
