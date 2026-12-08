"""`dp-instance component init`: get a joining component's template into a new checkout beside the
others, list it in the Membership List and add the checkout to the repository map.

The template comes at the instance's own release, the one `main` records, or with `--source` at
a commit of its Development Repository, with its sample configuration in `config/`. The entry in
`components.json` is the change that adds the component: a plan plans the component from its
checkout's `main`, and the apply creates its repository.

A source is also how a template the release doesn't name joins: the components its source's own
template manifest lists are its entry in the release's order, placed last.

A join with a source stores its manifest in the shared state: the manifest `main` is on with the
joined template at its source's commit, which names the release for every command once the
checkout's `main` records that commit. It is stored before the checkout is made, so no checkout
is ever left with nothing to name its release, and a join that fails removes it.
"""

from __future__ import annotations

from collections.abc import Mapping

from . import (
    applied,
    gitops,
    new_checkout,
    places,
    running,
    targets,
    template_access,
    template_sources,
)
from .instance import COMPONENTS, Mapped, stored_path
from .manifest import Manifest, family, published
from .membership import Membership
from .outcome import NO_CHANGES, Result, Stop, failed
from .session import Session
from .shared import Shared


def _on_source(
    session: Session, on: Manifest, template: str, sources: Mapping[str, str]
) -> tuple[Manifest, str]:
    """The release `main` is on, ``on``, with the joining template at its source's commit, read
    through the instance's key for the template's Development Repository. A template ``on``
    doesn't name joins its order last, with the components its source's own manifest lists."""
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
    joining = (
        template_sources.joining(instance, on, template, url, commits[template])
        if on.repository(template) is None
        else None
    )
    return targets.on_sources(on, commits, joining), "canary"


def _remove(shared: Shared, name: str) -> None:
    """Remove the join's stored manifest after a join that failed, if it can be."""
    try:
        shared.remove_manifest(name)
    except Stop:
        return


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
    screen.reading("Reading the instance's repositories")
    _, copies = places.mains(instance)
    recorded = places.records(copies)
    resolved = targets.resolve(releases, recorded, session.stored)
    if resolved is None:
        raise targets.part_merged(recorded)
    manifest = resolved.manifest
    channel = "stable" if published(manifest.origin) else "canary"
    if sources:
        manifest, channel = _on_source(session, manifest, template, sources)
    found = new_checkout.source(releases, manifest, channel, template)
    # `source` refuses a template the release doesn't include.
    joining = manifest.repository(template)
    assert joining is not None
    keys = tuple(component.key for component in joining.components)
    entries = listed.joining(keys, template, address)
    outputs = applied.attempt(instance, manifest, copies)
    runs = running.said(instance, releases, manifest, outputs, copies, session.stored)
    screen.header(
        instance.key,
        runs,
        works_on=running.works_on(f"Adding {template}", targets.title(manifest), runs),
    )
    screen.begin("the checkout")
    infrastructure = instance.infrastructure.stored
    shared = session.connect() if sources else None
    if shared:
        # Stored first: no published release names the source's commit, which the new checkout
        # records, so a checkout made with nothing stored would have no release to name.
        shared.add_manifest(manifest, sources, family(manifest.platform_version), resolved.through)
    try:
        new_checkout.make(
            screen,
            instance.key,
            found,
            destination,
            template_access.rewrites(instance.key, instance),
        )
        if gitops.origin(destination) is None:
            gitops.git("remote", "add", "origin", address, cwd=destination)
        screen.labelled("Origin:", address)
        new_checkout.sample(screen, destination)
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
    except BaseException:
        if shared:
            _remove(shared, manifest.origin)
        raise
    message = (
        f"{template} is set up at the instance's {targets.title(manifest)}. Commit "
        f"its entry in {infrastructure} on a branch, set your own values in the checkout's config/, "
        "and commit it to the checkout's main."
    )
    screen.ending(NO_CHANGES, message)
    detail = {
        "template": template,
        "platform_version": manifest.platform_version,
        "commit": found.commit,
        "checkout": str(destination),
        "origin": address,
        "listed": list(keys),
    }
    return Result("component init", NO_CHANGES, message, detail)
