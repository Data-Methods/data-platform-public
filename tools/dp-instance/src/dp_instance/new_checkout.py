"""A template's new checkout, which `foundation init` and `component init` make.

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

A repository a destroy forgot keeps its content on GitHub. Its `main` must name the instance, the
component and the template (`refuse_unkept`), at the target's Platform Version or an older one,
since a migrate unit that already ran doesn't run backwards. The template then goes on top of that
`main` (`on_kept`): the checkout's `main` is the repository's, and its next commit holds every path
but `config/` from the template, the paths the template doesn't hold removed, and `config/` as the
repository kept it. That commit, the baseline (`commit_kept`), carries the `KEPT_BASELINE` trailer,
by which the component's preflight takes it and the commits after it as what `first-push` sends.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from . import gitops, listing, places, template_access, template_sources
from .components import Cli, Log
from .manifest import VERSION, Manifest, version_key
from .outcome import Stop, failed
from .screen import Screen

# Where a template keeps its sample configuration, a folder for each component.
SAMPLE = "sample-config"
# The sample configuration's key, in the forms its names use: as written, without hyphens, and
# that in upper case. A new checkout's configuration has the instance's key in their place.
SAMPLE_KEY = re.compile(r"(?<![A-Za-z0-9])(ex-dp|exdp|EXDP)")
# Where `on_kept` fetches a kept repository's `main`, and where `refuse_unkept` reads it, apart
# from the template's own `origin/main`, which `repo init` checks the template commit against.
KEPT = "refs/remotes/origin/main"
READ = "refs/dp-instance/kept"
# What Git says of a repository that doesn't exist, as GitHub answers it or as a path holds none.
MISSING = re.compile(r"Repository not found|does not appear to be a git repository", re.IGNORECASE)
# What GitHub answers over SSH for a key it doesn't know, and for one no repository grants.
UNREGISTERED = re.compile(r"Permission denied \(publickey\)|Repository not found", re.IGNORECASE)
# The trailer that marks the template's commit on a kept repository's `main` as its baseline, which
# the engine's preflight takes, with the commits after it, as what `first-push` sends.
KEPT_BASELINE = "Kept-Repository-Baseline"


@dataclass(frozen=True)
class Source:
    """The template at a release's commit that a new checkout gets; ``development`` says the commit
    comes from the template's Development Repository.
    """

    template: str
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


def source(manifest: Manifest, template: str) -> Source:
    """The template's source in a release."""
    entry = manifest.templates.get(template)
    if entry is None:
        raise failed(
            f"Platform {manifest.platform_version} doesn't include the {template} template; nothing was "
            "made."
        )
    return Source(
        template,
        entry.commit,
        manifest.platform_version,
        template_sources.from_development(manifest, template),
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
        # A stop with a reason of its own names its own fix, which can quote GitHub's refusal.
        if stop.detail.get("reason") or not UNREGISTERED.search(stop.message):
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
    command = listing.read(found.template, destination).owner.command
    cli = Cli(command, destination, Log(None))
    built = cli.sync()
    if built.status != "done":
        raise failed(f"The environment in {destination} couldn't be built: {built.message}")
    initialized = cli.run("repo", "init", "--platform-version", found.platform_version)
    if initialized.status != "done":
        raise failed(f"{command} repo init failed: {initialized.message}")


def named(text: str, instance: str) -> str:
    """``text`` with the instance's key in place of the sample's, each in the same form."""
    compact = instance.replace("-", "")
    forms = {"ex-dp": instance, "exdp": compact, "EXDP": compact.upper()}
    return SAMPLE_KEY.sub(lambda match: forms[match.group(1)], text)


def filled(path: Path, known: Mapping[str, str]) -> list[str]:
    """Write each of ``known`` the JSON file at ``path`` has a field for; the fields written."""
    document = json.loads(path.read_text(encoding="utf-8"))
    fields = [name for name in known if name in document]
    if fields:
        document |= {name: known[name] for name in fields}
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        path.write_bytes(text.encode("utf-8"))
    return fields


def sample(
    screen: Screen,
    destination: Path,
    instance: str,
    known: Mapping[str, Mapping[str, str]] | None = None,
) -> None:
    """Copy the template's sample configuration into each empty folder of the checkout's `config/`,
    its names written from the instance's key, and in each file ``known`` names, the values the
    instance has for its fields."""
    samples = destination / SAMPLE
    copied, written = [], []
    for folder in sorted(samples.iterdir()) if samples.is_dir() else ():
        config = destination / "config" / folder.name
        if folder.is_dir() and not (config.is_dir() and any(config.iterdir())):
            shutil.copytree(folder, config, dirs_exist_ok=True)
            for path in sorted(config.rglob("*.json")):
                path.write_bytes(named(path.read_bytes().decode("utf-8"), instance).encode("utf-8"))
            copied.append(f"config/{folder.name}/")
            for name, values in (known or {}).items():
                path = config / name
                if path.is_file() and (fields := filled(path, values)):
                    written.append(f"config/{folder.name}/{name}: {', '.join(fields)}")
    screen.section(
        f"Configuration, copied from {SAMPLE}/:", [Text(f"- {folder}") for folder in copied]
    )
    screen.section("Filled in from the instance:", [Text(f"- {line}") for line in written])


@contextmanager
def removed_on_failure(destination: Path) -> Iterator[None]:
    """Remove the checkout this command made when what follows fails, so it can run again."""
    try:
        yield
    except BaseException:
        try:
            gitops.remove(destination)
        except OSError:
            pass  # the next run names the folder that is in its way
        raise


def make(
    screen: Screen,
    instance: str,
    found: Source,
    destination: Path,
    rules: list[tuple[str, str]],
    check: Callable[[Path], None] | None = None,
) -> None:
    """Make the template's new checkout at ``destination`` through the instance's key for it,
    passing Git every other template's ``rules`` as well; ``check`` reads the fetched template
    before its setup runs, and may refuse it."""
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
    with removed_on_failure(destination):
        with screen.busy(f"Fetching {found.template}"):
            try:
                fetch(destination, found)
            except Stop as stop:
                raise failed(
                    f"{found.template} at {found.commit[:7]} couldn't be fetched: "
                    f"{stop.message.rstrip('.')}. Nothing was made."
                ) from None
        if check is not None:
            check(destination)
        with screen.busy(f"Setting up {destination.name}"):
            set_up(destination, found)
    screen.labelled("Checkout:", str(destination))


def kept(address: str, *, missing: bool = False) -> bool:
    """Whether GitHub's repository at ``address`` holds a `main`: False when it holds no commit,
    or, with ``missing``, doesn't exist yet. One with commits but no `main` is refused."""
    try:
        listed = gitops.remote_git(
            "ls-remote", address, answer=lambda found: missing and _not_found(found.stderr)
        )
    except Stop as stop:
        raise failed(f"{address} can't be read: {stop.message} Nothing was made.") from None
    refs = [line.split("\t")[-1] for line in listed.stdout.splitlines() if line.strip()]
    if not listed.ok or not refs:
        return False
    if "refs/heads/main" not in refs:
        raise failed(
            f"{address} has commits but no main: the platform takes over an empty repository, or "
            "one it kept for this instance; nothing was made."
        )
    return True


def _not_found(stderr: str) -> bool:
    """Whether Git's answer says the repository doesn't exist: GitHub's answer for one it
    doesn't hold, or Git's for a path that holds none."""
    return MISSING.search(stderr) is not None


def _json(root: Path, path: str) -> dict:
    """A JSON object file of the fetched kept `main`; empty when it is missing or isn't one."""
    found = gitops.git("show", f"{READ}:{path}", cwd=root, check=False)
    try:
        value = json.loads(found.stdout) if found.ok else None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _same(url: object, address: str) -> bool:
    """Whether ``url`` names the repository at ``address``."""
    if not isinstance(url, str):
        return False
    try:
        found = gitops.parse_repository_url(url)
    except Stop:
        return False
    host, path = gitops.parse_repository_url(address)
    return (found[0], found[1].casefold()) == (host, path.casefold())


def refuse_unkept(
    fetched: Path, address: str, instance: str, component: str, found: Source, *, url: bool
) -> None:
    """Fetch the kept repository's `main` into ``fetched`` and refuse it unless its
    `config/<component>/component_setup.json` names ``instance``, and, with ``url``, the
    repository's own address, its `.dp-template/template-source.json` names the template, and
    its Platform Version is the target's or older."""
    gitops.remote_git(
        "fetch", "--quiet", "--no-tags", address, f"+refs/heads/main:{READ}", cwd=fetched
    )
    setup = _json(fetched, f"config/{component}/component_setup.json")
    record = _json(fetched, ".dp-template/template-source.json")
    if not (
        setup.get("platform_instance_key") == instance
        and record.get("template_repository_key") == found.template
        and (not url or _same(setup.get("repository_url"), address))
    ):
        raise failed(
            f"{address} has commits, and its main doesn't name {instance}'s {component}: the "
            "platform takes over an empty repository, or one it kept for this instance; nothing "
            "was made."
        )
    version = record.get("platform_version")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise failed(
            f"{address}'s .dp-template/template-source.json names no Platform Version: the "
            "platform takes over only a repository it kept, whose record says its release; "
            "nothing was made."
        )
    if version_key(version) > version_key(found.platform_version):
        raise failed(
            f"{address} is at Platform {version}, newer than Platform {found.platform_version}: "
            "a migrate unit that ran doesn't run backwards, so stand it up at its own Platform "
            "Version or a newer one; nothing was made."
        )


def on_kept(destination: Path, address: str) -> None:
    """Put the new checkout on the kept repository's `main`, ``address`` its `origin`: the
    checkout's `main` is that commit, its files the template's, and `config/` the kept one."""
    gitops.git("remote", "add", "origin", address, cwd=destination)
    gitops.remote_git(
        "fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/main:{KEPT}", cwd=destination
    )
    # `repo init` leaves `main` with no commit and nothing staged, so the next commit's tree is
    # the files here alone: the kept paths the template doesn't hold go.
    gitops.git("update-ref", "refs/heads/main", KEPT, cwd=destination)
    gitops.track_main(destination)
    shutil.rmtree(destination / "config", ignore_errors=True)
    if gitops.git("cat-file", "-e", f"{KEPT}:config", cwd=destination, check=False).ok:
        gitops.git("checkout", KEPT, "--", "config", cwd=destination)


def commit_kept(destination: Path, message: str, platform_version: str) -> None:
    """Commit everything in the new checkout on the kept `main` as its baseline, with ``message``
    and the `KEPT_BASELINE` trailer naming ``platform_version``."""
    gitops.git("add", "--all", cwd=destination)
    gitops.git(
        "commit",
        "--quiet",
        # A kept `main` already at the release changes nothing, and its baseline still marks where
        # the instance's own commits start, for the preflight.
        "--allow-empty",
        "-m",
        message,
        "-m",
        f"{KEPT_BASELINE}: {platform_version}",
        cwd=destination,
    )
