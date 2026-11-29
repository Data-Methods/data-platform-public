"""A template's new checkout, which `initial-deployment init` and `component init` make.

The checkout comes from the template's Release Repository, or, for a candidate's commit that no
published Release Manifest names, from its Development Repository. Its `origin` is that
repository's plain address, as `repo init` reads it. Git reaches it through the instance's key
for the template, by the key's SSH host alias and an `insteadOf` rule, as template access does
for every template.

Before anything is fetched, `git ls-remote` checks that GitHub accepts the key; when it doesn't,
nothing is made and the command ends with the registration request to send to Data Methods.
Windows' long paths are on, since a template's deepest file comes near 260 characters from the
checkout itself. `repo init` turns the checkout into the instance's repository, with a new Git
history on `main` that has no commit and no remote. A checkout that fails part way is removed, so
the command can run again from the start.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from . import gitops, places, template_access, template_sources
from .components import Cli, Log
from .manifest import Manifest, Releases, published
from .outcome import Stop, failed
from .screen import Screen

# Where a template keeps its sample configuration, a folder for each component.
SAMPLE = "sample-config"
# What GitHub answers over SSH for a key it doesn't know, and for one no repository grants.
UNREGISTERED = re.compile(r"Permission denied \(publickey\)|Repository not found", re.IGNORECASE)


@dataclass(frozen=True)
class Source:
    """The template at a release's commit that a new checkout gets.

    ``command`` is the command of the template's Repository Owner; ``development`` says the commit
    comes from the template's Development Repository.
    """

    template: str
    command: str
    commit: str
    platform_version: str
    development: bool

    @property
    def url(self) -> str:
        """The template repository's plain GitHub address."""
        suffix = template_access.DEVELOPMENT if self.development else ""
        return template_access.template_url(self.template + suffix)

    def access(self, instance: str) -> template_access.Access:
        """The instance's access to that repository."""
        suffix = template_access.DEVELOPMENT if self.development else ""
        return template_access.Access(instance, self.template + suffix)


def source(releases: Releases, manifest: Manifest, channel: str, template: str) -> Source:
    """The template's source in a release."""
    repository = manifest.repository(template)
    if repository is None or template not in manifest.sources:
        release = f"{'' if published(manifest.origin) else 'candidate '}Platform {manifest.platform_version}"
        raise failed(f"{release} doesn't include the {template} template; nothing was made.")
    return Source(
        template,
        repository.owner.command,
        manifest.sources[template],
        manifest.platform_version,
        template_sources.from_development(releases, manifest, channel, template),
    )


def rule(instance: str, found: Source) -> tuple[str, str]:
    """The Git `insteadOf` rule that sends the template's plain address through the instance's
    SSH alias for it."""
    access = found.access(instance)
    if not access.private.is_file():
        flag = " --development" if found.development else ""
        raise failed(
            f"This workstation has no key of instance {instance} for {access.template}, so its "
            "template can't be fetched; nothing was made. Set it up with `dp-instance "
            f"template-access setup {found.template}{flag} --instance {instance}`."
        )
    return f"url.{template_access.alias_url(access, found.url)}.insteadOf", found.url


def reachable(screen: Screen, instance: str, found: Source) -> None:
    """Check that Git reaches the template through the instance's alias. GitHub refuses a key
    Data Methods hasn't registered, and the command then shows the request to send."""
    access = found.access(instance)
    try:
        template_access.reach(access, found.url)
    except Stop as stop:
        if not UNREGISTERED.search(stop.message):
            raise
        template_access.ensure_public(access)
        public = access.public.read_text(encoding="utf-8").strip()
        template_access.show_request(screen, access, public, template_access.fingerprint(access))
        # GitHub's answer stays in the result, for whoever registers the key.
        raise Stop(
            "failed",
            f"Data Methods hasn't registered this instance's key for {access.template} yet. Send "
            "them the request above, then run this again. Nothing was made.",
            answer=stop.message,
        ) from None


def fetch(destination: Path, found: Source) -> None:
    """Fetch the template's `main` and the release's commit into the new checkout, and check
    the commit out on `main`."""
    gitops.git("init", "--quiet", "--initial-branch=main", cwd=destination)
    gitops.git("config", "core.longpaths", "true", cwd=destination)
    gitops.git("remote", "add", "origin", found.url, cwd=destination)
    gitops.remote_git(
        "fetch",
        "--quiet",
        "--no-tags",
        "origin",
        "+refs/heads/main:refs/remotes/origin/main",
        cwd=destination,
    )
    if not places.has(destination, found.commit):
        gitops.remote_git("fetch", "--quiet", "--no-tags", "origin", found.commit, cwd=destination)
    gitops.git(
        "-c",
        "advice.detachedHead=false",
        "checkout",
        "--quiet",
        "--force",
        "-B",
        "main",
        found.commit,
        cwd=destination,
    )


def set_up(destination: Path, found: Source) -> None:
    """Build the checkout's environment and run its `repo init` with the Platform Version."""
    cli = Cli(found.command, destination, Log(None))
    built = cli.sync()
    if built.status != "done":
        raise failed(f"The environment in {destination} couldn't be built: {built.message}")
    initialized = cli.run("repo", "init", "--platform-version", found.platform_version)
    if initialized.status != "done":
        raise failed(f"{found.command} repo init failed: {initialized.message}")


def sample(screen: Screen, destination: Path) -> None:
    """Copy the template's sample configuration into each empty folder of the checkout's `config/`."""
    samples = destination / SAMPLE
    copied = []
    for folder in sorted(samples.iterdir()) if samples.is_dir() else ():
        config = destination / "config" / folder.name
        if folder.is_dir() and not (config.is_dir() and any(config.iterdir())):
            shutil.copytree(folder, config, dirs_exist_ok=True)
            copied.append(f"config/{folder.name}/")
    screen.section(
        f"Configuration, copied from {SAMPLE}/:", [Text(f"- {folder}") for folder in copied]
    )


def make(
    screen: Screen, instance: str, found: Source, destination: Path, rules: list[tuple[str, str]]
) -> None:
    """Make the template's new checkout at ``destination`` through the instance's key for it,
    passing Git every other template's ``rules`` as well."""
    gitops.pass_configuration([*rules, rule(instance, found)])
    at = f"{found.commit[:12]}, Platform {found.platform_version}"
    screen.labelled("Template:", Text.assemble((found.url, "bold"), f" at {at}"))
    with screen.busy(f"Asking {found.template}'s template repository through its alias"):
        reachable(screen, instance, found)
    # Made here, so a failure removes only the folder this command made.
    try:
        destination.mkdir(parents=True)
    except FileExistsError:
        raise failed(f"{destination} is there already; nothing was made.") from None
    try:
        with screen.busy(f"Fetching {found.template}"):
            fetch(destination, found)
        with screen.busy(f"Setting up {destination.name}"):
            set_up(destination, found)
    except BaseException:
        try:
            gitops.remove(destination)
        except OSError:
            pass  # the next run names the folder that is in its way
        raise
    screen.labelled("Checkout:", str(destination))
