"""The components each Component Repository holds, as its template's own manifest lists them.

A template's `.dp-template/template-manifest.json` lists its components, each with its command,
its owner first: the component whose repository upgrade runs as it. A Component Repository holds
the file its template's commit ships, so a copy at any commit says what that commit holds.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from .outcome import failed

# A template's own manifest, and its schema version that lists the template's components.
TEMPLATE_MANIFEST = Path(".dp-template", "template-manifest.json")
TEMPLATE_MANIFEST_SCHEMA = 3
COMPONENT_KEY = re.compile(r"^[a-z][a-z0-9_-]*$")
COMMAND = re.compile(r"^[a-z][a-z0-9-]*$")


@dataclass(frozen=True)
class Component:
    key: str
    command: str


@dataclass(frozen=True)
class Repository:
    key: str
    components: tuple[Component, ...]

    @property
    def owner(self) -> Component:
        """The repository's Repository Owner, its first component."""
        return self.components[0]


def component(item: object) -> Component | None:
    """A component as a template manifest lists it: its key and its command. None for anything
    else."""
    if not isinstance(item, dict):
        return None
    key, command = item.get("key"), item.get("command")
    if not isinstance(key, str) or COMPONENT_KEY.fullmatch(key) is None:
        return None
    if not isinstance(command, str) or COMMAND.fullmatch(command) is None:
        return None
    return Component(key, command)


def listed(template: str, text: str, where: str) -> Repository:
    """The components a template's own manifest, ``text`` as ``where`` holds it, lists, its owner
    first.

    A manifest at another schema version lists none this dp-instance reads, and one that names
    another template is another template's.
    """
    manifest = f"The template manifest of {where}"
    try:
        document = json.loads(text)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise failed(f"{manifest} isn't a JSON object; nothing has changed.")
    schema = document.get("schema_version")
    if type(schema) is not int or schema != TEMPLATE_MANIFEST_SCHEMA:
        found = (
            f"is at schema version {schema}" if type(schema) is int else "names no schema version"
        )
        raise failed(
            f"{manifest} {found}, and a template lists its components at schema version "
            f"{TEMPLATE_MANIFEST_SCHEMA}; nothing has changed."
        )
    key = document.get("template_repository_key")
    if key != template:
        found = f"names the template {key}" if isinstance(key, str) and key else "names no template"
        raise failed(f"{manifest} {found}, not {template}; nothing has changed.")
    items = document.get("components")
    if not isinstance(items, list) or not items:
        raise failed(f"{manifest} lists no components; nothing has changed.")
    components = []
    for item in items:
        found_component = component(item)
        if found_component is None:
            raise failed(
                f"{manifest} lists {json.dumps(item)}, which isn't a component's key and command; "
                "nothing has changed."
            )
        components.append(found_component)
    keys = [item.key for item in components]
    twice = sorted({key for key in keys if keys.count(key) > 1})
    if twice:
        raise failed(f"{manifest} lists {', '.join(twice)} twice; nothing has changed.")
    return Repository(template, tuple(components))


def read(template: str, folder: Path) -> Repository:
    """The components a repository's copy, or a template's source, holds."""
    path = folder / TEMPLATE_MANIFEST
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise failed(
            f"{template} has no {TEMPLATE_MANIFEST.as_posix()}, which lists its components; "
            "nothing has changed."
        ) from None
    return listed(template, text, template)


def of(folders: Mapping[str, Path]) -> tuple[Repository, ...]:
    """Each repository's components, by template key; a component two repositories hold stops,
    since other components name outputs `<component>/<name>`."""
    found = tuple(read(template, folders[template]) for template in sorted(folders))
    held: dict[str, str] = {}
    for repository in found:
        for item in repository.components:
            if item.key in held:
                raise failed(
                    f"{held[item.key]} and {repository.key} both hold the component {item.key}; "
                    "nothing has changed."
                )
            held[item.key] = repository.key
    return found


def narrowed(
    repositories: tuple[Repository, ...], members: Collection[str]
) -> tuple[Repository, ...]:
    """The repositories narrowed to ``members``, the components the instance lists; a repository
    left with none is dropped."""
    return tuple(
        Repository(item.key, kept)
        for item in repositories
        if (kept := tuple(found for found in item.components if found.key in members))
    )
