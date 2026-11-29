"""`dp-instance component init`: get a joining component's template into a new checkout beside the
others, list it in the Membership List and add the checkout to the repository map.

The template comes at the instance's own release, the one `main` records, with its sample
configuration in `config/`. The entry in
`components.json` is the change that adds the component: a plan plans the component from its
checkout's `main`, and the apply creates its repository.
"""

from __future__ import annotations

from pathlib import Path

from . import applied, gitops, new_checkout, places, running, targets, template_access
from .instance import COMPONENTS, Mapped, stored_path
from .manifest import published, read_file
from .membership import Membership
from .outcome import NO_CHANGES, Result, failed
from .session import Session


def init(session: Session, template: str, address: str, file: str | None) -> Result:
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
    given = (read_file(Path(file)),) if file else ()
    _, copies = places.mains(instance)
    given = (*given, *session.candidates())
    manifest = targets.manifest_of(instance, releases, places.records(copies), given=given)
    targets.refuse_older(manifest, releases)
    channel = "stable" if published(manifest.origin) else "canary"
    found = new_checkout.source(releases, manifest, channel, template)
    # `source` refuses a template the release doesn't include.
    joining = manifest.repository(template)
    assert joining is not None
    keys = tuple(component.key for component in joining.components)
    entries = listed.joining(keys, template, address)
    outputs = applied.attempt(instance, manifest, copies)
    runs = running.said(instance, releases, manifest, outputs, copies, given)
    screen.header(
        instance.key,
        runs,
        works_on=running.works_on(f"Adding {template}", targets.title(manifest), runs),
    )
    screen.begin("the checkout")
    new_checkout.make(
        screen, instance.key, found, destination, template_access.rewrites(instance.key, instance)
    )
    if gitops.origin(destination) is None:
        gitops.git("remote", "add", "origin", address, cwd=destination)
    screen.labelled("Origin:", address)
    new_checkout.sample(screen, destination)
    infrastructure = instance.infrastructure.stored
    if entries:
        listed.write(entries)
    screen.labelled(
        "Listed:",
        f"{', '.join(keys)} in {infrastructure}'s {COMPONENTS}"
        + ("" if entries else ", as it already was"),
    )
    instance.repositories.append(
        Mapped(destination.resolve(), stored_path(instance.root, destination), address, template)
    )
    screen.labelled("Mapped:", str(instance.save()))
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
