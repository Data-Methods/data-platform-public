"""`dp-instance component init`: get a joining component's template into a new checkout beside the
others, list it in the Membership List and add the checkout to the repository map.

The template comes at the instance's own release, the one `main` records, or with `--source` at
a commit of its Development Repository, with its sample configuration in `config/`, which takes the
instance's key, tenant and state account and the repository's address. Its components
are the ones its new checkout's template manifest lists. The entry in `components.json` is the
change that adds the component: a plan plans the component from its checkout's `main`, and the
apply creates its repository. A repository a destroy kept, whose `main` names this instance and
component (`new_checkout.refuse_unkept`), takes the template on top as one commit, its `config/`
kept, and the apply imports it. A join that fails removes the checkout it made.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from . import (
    active,
    applied,
    gitops,
    listing,
    new_checkout,
    running,
    targets,
    template_access,
    template_sources,
)
from .active import Standing
from .instance import COMPONENTS, Mapped, stored_path
from .manifest import Entry, Manifest, built
from .membership import Membership
from .outcome import NO_CHANGES, Result, failed
from .session import Session


def _on_source(
    session: Session, on: Manifest, template: str, sources: Mapping[str, str]
) -> Manifest:
    """The release `main` is on, ``on``, with the joining template at its source's commit, read
    through the instance's key for the template's Development Repository."""
    instance = session.instance
    others = sorted(set(sources) - {template})
    if others:
        raise failed(
            f"component init gets {template} alone, and --source names {', '.join(others)}; "
            "nothing was made."
        )
    template_sources.require_development_keys(instance, [template], "A source")
    access = template_access.Access(instance.key, template + template_access.DEVELOPMENT)
    url = template_access.template_url(access.template)
    gitops.pass_configuration(
        [
            *template_access.rewrites(instance.key, instance),
            (f"url.{template_access.alias_url(access, url)}.insteadOf", url),
        ]
    )
    commits = template_sources.resolve({template: url}, sources)
    repo = url.removeprefix("https://github.com/")
    return targets.on_sources(on, {template: Entry(repo, commits[template], None)})


def _on_release(session: Session, on: Manifest, standing: Standing, template: str) -> Manifest:
    """The release `main` is on, ``on``, with the joining template at the commit its published
    release names."""
    releases = session.releases
    version = standing.published_as or standing.at
    if version not in releases.published():
        raise failed(
            f"Platform {standing.at} isn't published, so no release names {template}'s commit: "
            f"name one with --source {template}=<branch or commit>; nothing was made."
        )
    entry = releases.manifest(str(version)).templates.get(template)
    if entry is None:
        return on
    return built(on.platform_version, None, {**on.templates, template: entry}, on.origin)


def init(
    session: Session,
    template: str,
    address: str,
    sources: Mapping[str, str] | None = None,
) -> Result:
    instance, screen, releases = session.instance, session.screen, session.releases
    if not template_access.KEY.fullmatch(template):
        raise failed(
            f"{template!r} isn't a Template Repository Key: lowercase letters, digits and single hyphens."
        )
    if template in instance.components:
        raise failed(
            f"The repository map holds {template} already, at {instance.components[template].stored}."
        )
    destination = instance.root / template
    if destination.exists():
        raise failed(f"{destination} is there already; nothing was made.")
    if instance.infrastructure is None:
        raise failed(
            "The repository map holds no Infrastructure repository, whose list the entry joins."
        )
    listed = Membership.read(instance.infrastructure.path)
    listed.check_address(address)
    screen.reading("Reading the instance's repositories")
    _, copies = session.mains()
    manifest, standing = targets.on_main(active.on_main(copies), releases)
    if sources:
        manifest = _on_source(session, manifest, template, sources)
    else:
        manifest = _on_release(session, manifest, standing, template)
    found = new_checkout.source(manifest, template)
    outputs = applied.attempt(instance, copies)
    owner = applied.maintained(address, outputs.taken())
    if owner is not None:
        raise failed(
            f"{address} is the Managed Repository {owner} maintains, which is no component's own; "
            "nothing was made."
        )
    runs = running.said(instance, releases, outputs, copies)
    screen.header(
        instance.key,
        runs,
        works_on=running.works_on(f"Adding {template}", manifest, runs),
        listed=targets.sources(manifest),
    )
    screen.begin("the checkout")
    infrastructure = instance.infrastructure.stored
    held = {
        item.key: repository.key
        for repository in listing.of(copies)
        for item in repository.components
    }
    joined: list[tuple[tuple[str, ...], dict]] = []
    with screen.busy(f"Reading {address}"):
        held_main = new_checkout.kept(address, missing=True)

    def check(fetched: Path) -> None:
        """Refuse a template whose components another repository holds or the list can't take,
        before its checkout is set up."""
        keys = tuple(item.key for item in listing.read(template, fetched).components)
        taken = [f"{key}, which {held[key]} holds" for key in keys if key in held]
        if taken:
            raise failed(f"{template} lists {' and '.join(taken)}; nothing was made.")
        joined.append((keys, listed.joining(keys, template, address)))
        if held_main:
            new_checkout.refuse_unkept(fetched, address, instance.key, keys[0], found, url=False)

    new_checkout.make(
        screen,
        instance.key,
        found,
        destination,
        template_access.rewrites(instance.key, instance),
        check,
    )
    ((keys, entries),) = joined
    with new_checkout.removed_on_failure(destination):
        if held_main:
            new_checkout.on_kept(destination, address)
        else:
            if gitops.origin(destination) is None:
                gitops.git("remote", "add", "origin", address, cwd=destination)
            gitops.track_main(destination)
        screen.labelled("Origin:", address)
        location = session.located().location
        known = {
            "component_setup.json": {
                "tenant_id": location.tenant,
                "state_storage_account_id": location.account_id,
            },
            "source_control.json": {"url": address},
        }
        new_checkout.sample(screen, destination, instance.key, known)
        if held_main:
            new_checkout.commit_kept(
                destination,
                f"{targets.title(manifest)}: the template on the kept repository, its "
                "configuration kept",
                manifest.platform_version,
            )
        if entries:
            listed.write(entries)
        screen.labelled(
            "Listed:",
            f"{', '.join(keys)} in {infrastructure}'s {COMPONENTS}"
            + ("" if entries else ", as it already was"),
        )
        instance.repositories.append(
            Mapped(
                destination.resolve(), stored_path(instance.root, destination), address, template
            )
        )
        screen.labelled("Mapped:", str(instance.save()))
    title, release = targets.title(manifest), targets.release(manifest)
    message = (
        f"{template} is set up at the instance's {title}. Commit "
        f"its entry in {infrastructure} on a branch, set your own values in the checkout's config/, "
        "and commit it to the checkout's main."
        if not held_main
        else f"{template} is set up at the instance's {title} on its kept "
        f"repository, its config/ kept. Commit its entry in {infrastructure} on a branch, and "
        "commit any change to the checkout's config/ to its main."
    )
    shown = (
        targets.said(
            f"{template} is set up at the instance's {release}",
            manifest,
            f"Commit its entry in {infrastructure} on a branch, set your own values in the "
            "checkout's config/, and commit it to the checkout's main.",
        )
        if not held_main
        else targets.said(
            f"{template} is set up at the instance's {release} on its kept repository, its "
            "config/ kept",
            manifest,
            f"Commit its entry in {infrastructure} on a branch, and commit any change to the "
            "checkout's config/ to its main.",
        )
    )
    screen.ending(NO_CHANGES, shown)
    detail = {
        "template": template,
        "platform_version": manifest.platform_version,
        "commit": found.commit,
        "checkout": str(destination),
        "origin": address,
        "listed": list(keys),
    }
    return Result("component init", NO_CHANGES, message, detail)
