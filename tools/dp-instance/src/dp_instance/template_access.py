"""Template access: one dedicated read-only SSH key per Platform Instance and template.

`setup` restores or creates the key, keeps its copy in the Platform Infrastructure Key Vault the
Client Infrastructure Repository's configuration names, and writes the SSH host alias
`<instance>-<template>`, which reaches GitHub's SSH at ssh.github.com on port 443; `check`
confirms them and that Git reaches each template through its alias. A template's development
repository can have a key of its own, `<template>-dev`, which `setup --development` sets up.

Git's `insteadOf` rules for the aliases reach only the commands dp-instance starts, so a checkout
of a template's own repository keeps its own access. The private key is never shown, and passes
to and from the Azure CLI only in a file, never as an argument. Only the named Key Vault secrets
are read or written; the vault is never listed.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

from . import gitops, membership, processes
from .instance import COMPONENTS, INFRASTRUCTURE, Instance, SourceRecord, unmapped_infrastructure
from .outcome import ERROR, NO_CHANGES, Result, Stop, failed, naming
from .screen import LABEL, Screen, outcome_style

KEY = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
VAULT = re.compile(r"^[a-zA-Z0-9-]{3,24}$")
FOUNDATION = Path("config/infrastructure/platform_foundation.json")
SETUP = Path("config/infrastructure/component_setup.json")
DEVELOPMENT = gitops.DEVELOPMENT_SUFFIX
# A record URL naming github.com itself rather than an alias; the group is OWNER/NAME.
GITHUB_URL = re.compile(r"(?:git@github\.com:|https://github\.com/)(.+)")
NOT_CHECKED = "not checked"
UNMAPPED = f"{NOT_CHECKED}: no mapped repository uses this template"
# The organization that holds every Component Template Repository.
TEMPLATES = "https://github.com/Data-Methods"
# Said at a first access, since nothing here can see a key held on another workstation.
# The stop reason for a Git whose ssh doesn't read the template access aliases.
SSH_COMMAND = "ssh-command"
# The stop reason for a network that blocks GitHub's SSH, which only its administrators fix.
NETWORK = "network"
# The stop reason for GitHub's host key not yet in known_hosts, confirmed once at a terminal.
HOST_KEY = "host-key"
ELSEWHERE = (
    "If this instance's key is already on another workstation, run dp-instance template-access setup "
    "there instead, which stores it in the vault, so no new key needs registering"
)
# Errors for a vault host name that doesn't resolve. A private DNS zone without the vault's
# record, or no network, looks the same, so Azure Resource Manager confirms the vault is missing.
NO_SUCH_HOST = re.compile(
    r"Name or service not known|No address associated with hostname|nodename nor servname provided"
    r"|No such host is known|\[Errno 11001\] getaddrinfo failed",
    re.IGNORECASE,
)


def _key(value: str, label: str) -> str:
    if not KEY.fullmatch(value) or len(value) > 63:
        raise failed(
            f"{value!r} isn't a valid {label}: lowercase letters, digits and single hyphens."
        )
    return value


def ssh_root() -> Path:
    """Every instance's template access keys on this workstation, in `<instance>/<template>/`."""
    return Path.home() / ".ssh" / "data-platform"


def managed_config() -> Path:
    """The SSH configuration dp-instance writes, one `Host` per key on this workstation."""
    return ssh_root() / "template-access.conf"


def key_folders() -> list[tuple[str, str]]:
    """Each instance and template with a key folder on this workstation."""
    root = ssh_root()
    if not root.is_dir():
        return []
    return [
        (instance.name, template.name)
        for instance in sorted(root.iterdir())
        if instance.is_dir() and KEY.fullmatch(instance.name)
        for template in sorted(instance.iterdir())
        if template.is_dir() and KEY.fullmatch(template.name)
    ]


@dataclass(frozen=True)
class Access:
    """One instance's access to one template repository: its key files, alias and secret."""

    instance: str
    template: str

    @property
    def ssh_root(self) -> Path:
        return ssh_root()

    @property
    def user_config(self) -> Path:
        return Path.home() / ".ssh" / "config"

    @property
    def managed_config(self) -> Path:
        return managed_config()

    @property
    def include(self) -> str:
        """The managed configuration as the user's `Include` names it: relative to `~/.ssh`."""
        return self.managed_config.relative_to(self.user_config.parent).as_posix()

    @property
    def include_lines(self) -> list[str]:
        """The `Include` lines setup puts first in the user's SSH configuration. Every OpenSSH
        resolves the relative one in its own home. On Windows an absolute one follows for Windows
        OpenSSH, whatever `HOME` Git gives it; Git's bundled ssh reads it as relative and skips
        it."""
        lines = [f"Include {self.include}"]
        if sys.platform == "win32":
            lines.append(f'Include "{self.managed_config.as_posix()}"')
        return lines

    @property
    def directory(self) -> Path:
        return self.ssh_root / self.instance / self.template

    @property
    def private(self) -> Path:
        return self.directory / "template-read"

    @property
    def identity(self) -> str:
        """The private key as the SSH configuration names it: under `~`, which every OpenSSH
        resolves in its own home, Git for Windows' bundled one included."""
        return "~/" + self.private.relative_to(Path.home()).as_posix()

    @property
    def public(self) -> Path:
        return self.directory / "template-read.pub"

    @property
    def secret(self) -> str:
        return f"dm-template-read-{self.template}"

    @property
    def alias(self) -> str:
        return f"{self.instance}-{self.template}"

    @property
    def comment(self) -> str:
        return f"{self.instance} {self.template} template-read"


# Files and permissions --------------------------------------------------------------------


def _identity() -> str:
    domain, user = os.environ.get("USERDOMAIN"), os.environ.get("USERNAME")
    return f"{domain}\\{user}" if domain and user else (user or "")


def restrict_directory(path: Path) -> None:
    if sys.platform == "win32":
        processes.run(
            "icacls", str(path), "/inheritance:r", "/grant:r", f"{_identity()}:(OI)(CI)(F)"
        )
        return
    path.chmod(stat.S_IRWXU)


def restrict_file(path: Path, *, private: bool) -> None:
    if sys.platform == "win32":
        processes.run("icacls", str(path), "/inheritance:r", "/grant:r", f"{_identity()}:(F)")
        return
    path.chmod(0o600 if private else 0o644)


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    restrict_directory(path)


def write_atomically(path: Path, value: str, *, private: bool) -> None:
    ensure_directory(path.parent)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            stream.write(value)
        restrict_file(temporary, private=private)
        os.replace(temporary, path)
        restrict_file(path, private=private)
    finally:
        temporary.unlink(missing_ok=True)


# Keys -------------------------------------------------------------------------------------


def windows_line_endings(path: Path) -> bool:
    """Whether a key file holds Windows line endings, which Git for Windows' ssh-keygen doesn't
    read."""
    return b"\r\n" in path.read_bytes()


def line_feeds(path: Path) -> bool:
    """Rewrite a key file with Windows line endings to line feeds only; whether it did."""
    if not windows_line_endings(path):
        return False
    value = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    write_atomically(path, value, private=True)
    return True


def public_identity(value: str, label: str) -> str:
    fields = value.split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise failed(f"{label} isn't a valid Ed25519 public key.")
    return f"{fields[0]} {fields[1]}"


def derived_public(private: Path) -> str:
    found = processes.run("ssh-keygen", "-y", "-P", "", "-f", str(private), check=False)
    if not found.ok:
        raise failed(f"ssh-keygen can't read the private key {private}: {found.first_error_line()}")
    return public_identity(found.stdout, str(private))


def same_key(first: Path, second: Path) -> bool:
    return derived_public(first) == derived_public(second)


def ensure_public(access: Access) -> None:
    derived = derived_public(access.private)
    if access.public.is_file():
        recorded = public_identity(access.public.read_text(encoding="utf-8"), str(access.public))
        if derived != recorded:
            raise failed(
                f"The Template Read Keypair is inconsistent: {access.private} doesn't match {access.public}."
            )
        restrict_file(access.public, private=False)
        return
    write_atomically(access.public, f"{derived} {access.comment}\n", private=False)


def new_keypair(access: Access) -> None:
    ensure_directory(access.directory)
    processes.run(
        "ssh-keygen",
        "-q",
        "-t",
        "ed25519",
        "-N",
        "",
        "-C",
        access.comment,
        "-f",
        str(access.private),
    )
    restrict_file(access.private, private=True)
    restrict_file(access.public, private=False)


def fingerprint(access: Access) -> str:
    fields = processes.run(
        "ssh-keygen", "-l", "-E", "sha256", "-f", str(access.public)
    ).stdout.split()
    if len(fields) < 2 or not fields[1].startswith("SHA256:"):
        raise failed(f"Couldn't derive the public key's fingerprint from {access.public}.")
    return fields[1]


# Key Vault --------------------------------------------------------------------------------


def secret_state(vault: str, name: str, subscription: str | None = None) -> bool | None:
    """Whether the vault holds the named secret, reading only its ID; None when Azure has no
    such vault, as Azure Resource Manager confirms in ``subscription``. Any other failure, such
    as a missing right or a network error, stops."""
    found = processes.run(
        "az",
        "keyvault",
        "secret",
        "show",
        "--vault-name",
        vault,
        "--name",
        name,
        "--query",
        "id",
        "--output",
        "tsv",
        "--only-show-errors",
        check=False,
    )
    if found.ok:
        return True
    text = found.stdout + found.stderr
    host = f"{vault.casefold()}.vault."
    if (
        "VaultNotFound" in text or (host in text.casefold() and NO_SUCH_HOST.search(text))
    ) and _no_vault(vault, subscription):
        return None
    if re.search(r"SecretNotFound|not found", text, re.IGNORECASE):
        return False
    raise failed(
        f"Couldn't tell whether Key Vault secret {vault}/{name} exists: {found.first_error_line()}"
    )


def _no_vault(vault: str, subscription: str | None) -> bool:
    """Whether Azure Resource Manager reports no vault of this name. Any other answer leaves the
    decision to the secret read's own error."""
    found = processes.run(
        "az",
        "keyvault",
        "show",
        "--name",
        vault,
        *(("--subscription", subscription) if subscription else ()),
        "--query",
        "id",
        "--output",
        "tsv",
        "--only-show-errors",
        check=False,
    )
    return (
        not found.ok
        and re.search(
            r"ResourceNotFound|not found within subscription", found.stdout + found.stderr
        )
        is not None
    )


def vault_has(vault: str, name: str) -> bool:
    """Whether the vault holds the named secret, reading only its ID."""
    held = secret_state(vault, name)
    if held is None:
        raise failed(f"Key Vault {vault} doesn't exist.")
    return held


def existing_vault(vault: str | None, name: str, subscription: str | None) -> str | None:
    """The vault the configuration names, or None while Azure has no such vault yet, as before
    `platform_foundation` creates it; template access then works as with no vault."""
    return vault if vault and secret_state(vault, name, subscription) is not None else None


def download(vault: str, name: str, destination: Path) -> bool:
    """Download a secret's value into a file only its owner reads, with line feeds only; False
    when the vault holds no such secret.

    On Windows the Azure CLI writes the file with Windows line endings.
    """
    write_atomically(destination, "", private=True)
    try:
        found = processes.run(
            "az",
            "keyvault",
            "secret",
            "download",
            "--vault-name",
            vault,
            "--name",
            name,
            "--file",
            str(destination),
            "--encoding",
            "utf-8",
            "--overwrite",
            "--output",
            "none",
            "--only-show-errors",
            check=False,
        )
    finally:
        if destination.is_file():
            restrict_file(destination, private=True)
    if found.ok:
        line_feeds(destination)
        return True
    if re.search(r"SecretNotFound|not found", found.stdout + found.stderr, re.IGNORECASE):
        return False
    raise failed(f"az keyvault secret failed: {found.first_error_line()}")


def _scratch(access: Access, suffix: str) -> Path:
    return access.directory / f".template-read.{uuid.uuid4().hex}.{suffix}"


def vault_copy(access: Access, vault: str) -> Path | None:
    """The vault's copy of the key, downloaded once into a scratch file beside it that the
    caller removes; None when the vault holds none. A key folder made only for the download is
    removed again, so it never looks like a template set up here."""
    made = not access.directory.is_dir()
    ensure_directory(access.directory)
    fetched = _scratch(access, "download")
    held = False
    try:
        held = download(vault, access.secret, fetched)
    finally:
        if not held:
            fetched.unlink(missing_ok=True)
            if made:
                try:
                    access.directory.rmdir()
                except OSError:
                    pass  # something else is in it now
    return fetched if held else None


def restore_from(access: Access, copy: Path) -> None:
    """Make the vault's copy, once it proves a private key, this workstation's key."""
    candidate = _scratch(access, "candidate")
    try:
        os.replace(copy, candidate)
        restrict_file(candidate, private=True)
        derived_public(candidate)
        os.replace(candidate, access.private)
        restrict_file(access.private, private=True)
        ensure_public(access)
    finally:
        candidate.unlink(missing_ok=True)


def save_to_vault(access: Access, vault: str) -> None:
    processes.run(
        "az",
        "keyvault",
        "secret",
        "set",
        "--vault-name",
        vault,
        "--name",
        access.secret,
        "--file",
        str(access.private),
        "--encoding",
        "utf-8",
        "--content-type",
        "application/x-openssh-private-key",
        "--tags",
        f"platform-instance-key={access.instance}",
        f"template-repository-key={access.template}",
        "--output",
        "none",
        "--only-show-errors",
    )


# SSH configuration ------------------------------------------------------------------------


def _posix(path: str | Path) -> str:
    text = str(path).strip('"').replace("\\", "/")
    return text.casefold() if sys.platform == "win32" else text


def managed_text() -> str:
    """The managed SSH configuration: one `Host` per key on this workstation, each using only its
    key."""
    lines = ["# Managed by dp-instance template-access. Do not edit by hand."]
    for instance, template in key_folders():
        entry = Access(instance, template)
        if entry.private.is_file():
            lines += [
                "",
                f"Host {entry.alias}",
                f"    HostName {gitops.TEMPLATE_HOST}",
                f"    Port {gitops.TEMPLATE_PORT}",
                f"    HostKeyAlias {gitops.TEMPLATE_HOST_KEY}",
                f"    ConnectTimeout {gitops.TEMPLATE_CONNECT_TIMEOUT}",
                "    User git",
                f"    IdentityFile {entry.identity}",
                "    IdentitiesOnly yes",
            ]
    return "\n".join(lines) + "\n"


def update_managed_config() -> None:
    """Rewrite the managed SSH configuration whole."""
    write_atomically(managed_config(), managed_text(), private=True)


def refresh_managed_config() -> None:
    """Rewrite the managed SSH configuration when this workstation has one that differs from what
    this dp-instance writes. Every command does this first, so the first template fetch after an
    upgrade of dp-instance already reaches GitHub the way it does."""
    path = managed_config()
    try:
        if path.is_file() and path.read_text(encoding="utf-8") != managed_text():
            update_managed_config()
    except OSError as error:
        raise failed(
            f"Couldn't rewrite the template access SSH configuration {path}: {error}"
        ) from None


def effective_problem(access: Access, config: Path) -> str | None:
    """Why the alias's effective SSH settings don't use only its dedicated key, if they don't."""
    found = processes.run("ssh", "-G", "-F", str(config), access.alias, check=False)
    if not found.ok:
        return f"ssh -G {access.alias} failed: {found.first_error_line()}"
    values: dict[str, list[str]] = {}
    for line in found.stdout.splitlines():
        name, _, value = line.partition(" ")
        if value:
            values.setdefault(name.lower(), []).append(value.strip())
    identities = [_posix(item) for item in values.get("identityfile", [])]
    if (
        values.get("hostname", [""])[0] != gitops.TEMPLATE_HOST
        or values.get("port", [""])[0] != str(gitops.TEMPLATE_PORT)
        or values.get("hostkeyalias", [""])[0] != gitops.TEMPLATE_HOST_KEY
        or values.get("user", [""])[0] != "git"
        or values.get("identitiesonly", [""])[0] != "yes"
        or identities != [_posix(access.identity)]
    ):
        return (
            f"the effective SSH configuration for {access.alias} doesn't reach "
            f"{gitops.TEMPLATE_HOST} on port {gitops.TEMPLATE_PORT} with only its dedicated key"
        )
    return None


def ensure_include(access: Access) -> None:
    """Put the `Include` lines first in the user's SSH configuration, keeping every other line
    and replacing any earlier `Include` of the same file."""
    config = access.user_config
    ensure_directory(config.parent)
    if config.is_symlink():
        raise failed(
            f"The SSH configuration {config} is a symlink; add the Include by hand. It wasn't replaced."
        )
    current = config.read_text(encoding="utf-8") if config.is_file() else ""
    newline = "\r\n" if "\r\n" in current else "\n"
    replaced = {_posix(access.include), _posix(access.managed_config.as_posix())}
    kept = []
    for line in re.split(r"\r?\n", current):
        content = line.split("#", 1)[0].strip()
        match = re.fullmatch(r"(?i)include\s+(.+)", content)
        if match and _posix(match.group(1).strip()) in replaced:
            continue
        kept.append(line)
    while kept and kept[-1] == "":
        kept.pop()
    updated = newline.join(access.include_lines) + newline
    if kept:
        updated += newline + newline.join(kept) + newline
    if current == updated:
        problem = effective_problem(access, config)
        if problem:
            raise failed(problem + ". Review the conflicting Host rules, then run setup again.")
        return
    candidate = config.parent / f".config.{uuid.uuid4().hex}.candidate"
    try:
        write_atomically(candidate, updated, private=True)
        problem = effective_problem(access, candidate)
        if problem:
            raise failed(problem + ". Review the conflicting Host rules, then run setup again.")
        os.replace(candidate, config)
        restrict_file(config, private=True)
    finally:
        candidate.unlink(missing_ok=True)


# Git --------------------------------------------------------------------------------------


def alias_url(access: Access, url: str) -> str | None:
    """The same repository through the alias, for a record naming plain or HTTPS github.com."""
    match = GITHUB_URL.fullmatch(url)
    return f"git@{access.alias}:{match.group(1)}" if match else None


def rewrites(key: str, instance: Instance) -> list[tuple[str, str]]:
    """The rules for each mapped template, as `_rules` gives them."""
    return _rules(key, {template: mapped.path for template, mapped in instance.components.items()})


def _rules(key: str, checkouts: dict[str, Path]) -> list[tuple[str, str]]:
    """Git `insteadOf` rules sending each template's record URLs that name github.com itself
    through the instance's alias, for its Release and Development Repositories, where this
    workstation has the key. Git takes them through its environment configuration."""
    found = []
    for template, checkout in checkouts.items():
        try:
            record = SourceRecord.read(checkout)
            urls = (
                [(template, record.release_url), (template + DEVELOPMENT, record.development_url)]
                if record is not None
                else []
            )
        except Stop:
            # An unreadable record gets no rule; that template's own setup reports it.
            continue
        for name, url in urls:
            access = Access(key, name)
            base = alias_url(access, url)
            if base is not None and access.private.is_file():
                found.append((f"url.{base}.insteadOf", url))
    return found


def _pass_rules(key: str, start: Path) -> None:
    """Pass the rules for the templates `_checkouts` finds, and the keys on this workstation, to
    the Git commands that follow."""
    gitops.pass_configuration(_rules(key, _checkouts(start)))


def _unheld(access: Access, key_vault: str) -> str:
    """A template whose key the vault doesn't hold, naming the setup that fixes it. Without the
    key on this workstation either, it is a first access."""
    template = access.template.removesuffix(DEVELOPMENT)
    flag = " --development" if access.template.endswith(DEVELOPMENT) else ""
    command = f"dp-instance template-access setup {template}{flag}"
    if access.private.is_file():
        return naming(f"Key Vault {key_vault} has no secret {access.secret}.", command)
    return (
        f"{access.template} has no template access for this instance yet: Key Vault {key_vault} holds "
        f"no {access.secret}. Its first access, `{command}`, creates a key, stores it in "
        f"{key_vault} and prints the request Data Methods registers. {ELSEWHERE}."
    )


def ssh_command() -> str:
    """The command that has Git run the OpenSSH `setup` checks the aliases with; it's named,
    never run."""
    path = Path(processes.executable("ssh")).as_posix()
    value = f"'{path}'" if " " in path else path
    return f'git config --global core.sshCommand "{value}"'


def _rewriting(url: str, through: str) -> tuple[str, str] | None:
    """The `insteadOf` rule in a Git configuration file that sends ``url`` to ``through``: its
    name and its file, as Git prints them. dp-instance's own rules, which Git takes from the
    command line, aren't one; the operator's own configuration is theirs to change."""
    found = gitops.git(
        "config",
        "--null",
        "--show-scope",
        "--show-origin",
        "--get-regexp",
        r"^url\..*\.insteadof$",
        check=False,
    )
    fields = found.stdout.split("\0") if found.ok else []
    for scope, origin, entry in zip(fields[0::3], fields[1::3], fields[2::3], strict=False):
        key, _, value = entry.partition("\n")
        base = key.removeprefix("url.").removesuffix(".insteadof")
        if (
            scope != "command"
            and origin.startswith("file:")
            and value
            and url.startswith(value)
            and through == base + url.removeprefix(value)
        ):
            return f"url.{base}.insteadOf", origin.removeprefix("file:")
    return None


def reach(access: Access, url: str) -> str:
    """A note that Git reaches ``url`` through the alias, with its own rules and the ssh it runs,
    naming the repository by its GitHub HTTPS URL whatever form the record uses."""
    prefix = f"git@{access.alias}:"
    through = gitops.git("ls-remote", "--get-url", url).stdout.strip()
    if not through.startswith(prefix):
        source = "directly" if through == url else f"from {through}"
        rule = _rewriting(url, through)
        named = (
            f": the rule {rule[0]} in {rule[1]} sends it there. Remove it with "
            f'`git config --file "{rule[1]}" --unset-all "{rule[0]}"`, then run this command again'
            if rule is not None
            else ""
        )
        raise failed(f"Git fetches {url} {source}, not through {access.alias}{named}")
    found = gitops.git("ls-remote", url, "HEAD", check=False)
    if found.ok:
        return f"https://github.com/{through.removeprefix(prefix)} answers through {access.alias}"
    if re.search(
        f"could not resolve hostname {re.escape(access.alias)}", found.stderr, re.IGNORECASE
    ):
        raise Stop(
            "failed",
            naming(
                f"Git can't use {access.alias}: the ssh Git runs doesn't read the SSH configuration "
                "that names it.",
                ssh_command(),
            ),
            reason=SSH_COMMAND,
        )
    message = gitops.explained(f"{url} doesn't answer: {found.first_error_line()}", found.stderr)
    if gitops.host_key_unconfirmed(found.stderr):
        raise Stop("failed", message, reason=HOST_KEY)
    if gitops.TEMPLATE_BLOCKED.search(found.stderr):
        raise Stop("failed", message, reason=NETWORK)
    raise failed(message)


# Commands ---------------------------------------------------------------------------------


def _infrastructure(start: Path) -> Path | None:
    """The Client Infrastructure Repository whose configuration names the vault: the mapped one
    or, with no map yet, as at a first deployment, the checkout the command runs in."""
    try:
        mapped = Instance.find(start).infrastructure
    except Stop:
        return unmapped_infrastructure(start)
    return mapped.path if mapped is not None else None


def _configured(start: Path, file: Path, *keys: str) -> str | None:
    """A setting the Client Infrastructure Repository's configuration holds, when it's there to
    read."""
    try:
        infrastructure = _infrastructure(start.resolve())
        if infrastructure is None:
            return None
        found = json.loads((infrastructure / file).read_text(encoding="utf-8"))
        for key in keys:
            found = found[key]
    except (Stop, OSError, ValueError, KeyError, TypeError):
        return None
    return found if isinstance(found, str) else None


def _configured_vault(start: Path) -> str | None:
    """The Platform Infrastructure Key Vault the configuration names."""
    name = _configured(start, FOUNDATION, "infrastructure_key_vault", "name")
    return name if name and VAULT.fullmatch(name) else None


def _subscription(start: Path) -> str | None:
    """The instance's Azure subscription, as the configuration names it."""
    return _configured(start, SETUP, "subscription_id")


def _instance_key(given: str | None, start: Path) -> str:
    """The Platform Instance Key: the one `--instance` names, else the map's or, before the
    instance is mapped, the one the checkout the command runs in records. An `--instance` that
    differs from that record is refused, so no instance's key goes to another's vault."""
    named = _key(given, "Platform Instance Key") if given else None
    try:
        mapped = Instance.find(start).key
    except Stop:
        mapped = None
    if mapped is not None:
        return named or mapped
    found = _configured(start, SETUP, "platform_instance_key")
    recorded = _key(found, "Platform Instance Key") if found else None
    if named and recorded and named != recorded:
        raise failed(
            f"--instance names {named}, but this Client Infrastructure Repository's "
            f"{SETUP.as_posix()} records {recorded}; nothing changed."
        )
    found_key = named or recorded
    if found_key:
        return found_key
    raise failed(
        "Name the Platform Instance with --instance, or run this in a mapped instance folder."
    )


@dataclass
class Report:
    """What setup did for one template's access, and what's wrong with it."""

    access: Access
    template: str
    done: list[str] = field(default_factory=list)
    reach: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    created: bool = False
    public: str | None = None
    fingerprint: str | None = None
    # How long its setup took, in seconds.
    seconds: float = 0.0

    @property
    def development(self) -> bool:
        return self.access.template.endswith(DEVELOPMENT)

    def describe(self, key_vault: str | None) -> dict:
        return {
            "template": self.template,
            "development": self.development,
            "alias": self.access.alias,
            "private_key_path": str(self.access.private),
            "public_key": self.public,
            "fingerprint": self.fingerprint,
            "key_vault_secret": f"{key_vault}/{self.access.secret}" if key_vault else None,
            "created": self.created,
            "reach": self.reach,
            "problems": self.problems,
        }


def setup(
    screen: Screen,
    start: Path,
    template: str | None,
    *,
    instance: str | None,
    development: bool,
) -> Result:
    """Set up one template's access or, with none named, every mapped template's whose key the
    vault holds, development keys included. Without a configured vault, or before Azure has it,
    the key stays on this workstation alone."""
    if template is not None:
        template = _key(template, "Template Repository Key")
    if development and template is None:
        raise failed(
            "--development sets up one template's development repository key: name the template. "
            "Setup with no template restores every development repository key the vault holds."
        )
    key_vault = _configured_vault(start)
    key = _instance_key(instance, start)
    every = None if template else _every_template(start, key, key_vault)
    for tool in (
        "ssh-keygen",
        "ssh",
        "git",
        *(("icacls",) if sys.platform == "win32" else ()),
        *(("az",) if key_vault else ()),
    ):
        processes.executable(tool)
    if template:
        started = time.monotonic()
        access = Access(key, template + (DEVELOPMENT if development else ""))
        held = secret_state(key_vault, access.secret, _subscription(start)) if key_vault else None
        if held is None:
            key_vault = None
        copy = vault_copy(access, key_vault) if held and key_vault else None
        if held and copy is None:
            # Never a new key over one the vault holds.
            raise failed(
                f"Key Vault {key_vault} holds {access.secret}, but downloading it found nothing; nothing "
                "changed. Run the command again."
            )
        report = _set_up(
            start, access, template, key_vault=key_vault, copy=copy, development=development
        )
        report.seconds = time.monotonic() - started
        reports = [report]
    else:
        # `_every_template` refuses a setup of every template without a vault.
        assert every is not None and key_vault is not None
        reports = [report for name in every for report in _restore(start, key, name, key_vault)]
    _show(screen, key, reports, single=every is None, key_vault=key_vault)

    detail = (
        reports[0].describe(key_vault)
        if every is None
        else {"templates": [report.describe(key_vault) for report in reports]}
    )
    failing = [report.access.template for report in reports if report.problems]
    if failing:
        message = f"Template access has problems for {', '.join(failing)}."
        screen.ending(ERROR, message)
        return Result("template-access setup", ERROR, message, {"instance": key, **detail})
    message = "Template access is set up locally."
    screen.ending(NO_CHANGES, message)
    return Result("template-access setup", NO_CHANGES, message, {"instance": key, **detail})


def store(screen: Screen, start: Path, instance: str) -> None:
    """Keep a copy of each template key this workstation holds for the instance's mapped
    templates in the Platform Infrastructure Key Vault, as setup does; a key the vault holds
    already must match."""
    key_vault = _configured_vault(start)
    if key_vault is None:
        raise failed(f"{FOUNDATION.as_posix()} names no Platform Infrastructure Key Vault.")
    subscription = _subscription(start)
    for template in _mapped_templates(start):
        for development in (False, True):
            access = Access(instance, template + (DEVELOPMENT if development else ""))
            if not access.private.is_file():
                continue
            held = secret_state(key_vault, access.secret, subscription)
            if held is None:
                raise failed(
                    f"Key Vault {key_vault}, which {FOUNDATION.as_posix()} names, doesn't exist."
                )
            copy = vault_copy(access, key_vault) if held else None
            if held and copy is None:
                raise failed(
                    f"Key Vault {key_vault} holds {access.secret}, but downloading it found nothing. "
                    "Run the command again."
                )
            try:
                done, _ = _key_files(access, key_vault=key_vault, copy=copy)
            finally:
                if copy is not None:
                    copy.unlink(missing_ok=True)
            if done:
                screen.blank()
            for line in done:
                screen.note(line)


def _every_template(start: Path, key: str, key_vault: str | None) -> list[str]:
    """Every template the repository map holds, but for a template whose every component is listed
    `enabled: false`, for a setup that names none; the vault to restore them from must exist."""
    if not key_vault:
        raise failed(
            "Name a template, or run this in the instance folder once .dp-instance/repositories.json maps "
            "the Client "
            f"Infrastructure Repository, whose {FOUNDATION.as_posix()} names the Platform Infrastructure "
            "Key Vault to restore every template's key from."
        )
    removed = _removed_templates(start)
    templates = [name for name in _mapped_templates(start) if name not in removed]
    if not templates:
        raise failed(
            "Name a template, or run this in a mapped instance folder: .dp-instance/repositories.json names "
            "them."
        )
    if existing_vault(key_vault, Access(key, templates[0]).secret, _subscription(start)) is None:
        raise failed(
            f"Key Vault {key_vault}, which {FOUNDATION.as_posix()} names, doesn't exist yet, so there are "
            "no keys to restore from it."
        )
    return templates


def _restore(start: Path, instance: str, template: str, key_vault: str) -> list[Report]:
    """Restore one template's keys from the vault, for a setup of every template.

    The key the instance reads the template with is its release repository's, or on candidate
    commits its development repository's: that one is set up from the vault or, for a
    development key, from this workstation, and when neither holds it the setup that fixes it is
    reported. The other key is set up only when the vault holds one.
    """
    candidate = _on_candidate(start, template)
    reports = []
    for development in (False, True):
        started = time.monotonic()
        access = Access(instance, template + (DEVELOPMENT if development else ""))
        needed = development == candidate
        try:
            copy = vault_copy(access, key_vault)
            if copy is not None or (development and candidate and access.private.is_file()):
                reports.append(
                    _set_up(
                        start,
                        access,
                        template,
                        key_vault=key_vault,
                        copy=copy,
                        development=development,
                    )
                )
            elif needed:
                reports.append(Report(access, template, problems=[_unheld(access, key_vault)]))
        except Stop as stop:
            reports.append(Report(access, template, problems=[stop.message]))
        if reports and reports[-1].access == access:
            reports[-1].seconds = time.monotonic() - started
    return reports


def _on_candidate(start: Path, template: str) -> bool:
    """Whether the instance reads ``template`` on candidate commits, from its development
    repository."""
    checkout = _checkouts(start).get(template)
    try:
        recorded = SourceRecord.read(checkout) if checkout is not None else None
    except Stop:
        # The setup that reads it reports it, against this template alone; a check stops on it.
        return False
    return recorded is not None and recorded.channel != "stable"


def _set_up(
    start: Path,
    access: Access,
    template: str,
    *,
    key_vault: str | None,
    copy: Path | None,
    development: bool,
) -> Report:
    """Set up one template's key, its vault copy and its SSH host alias, then check Git reaches
    it unless the key is new and not yet registered. It removes ``copy``, the vault's downloaded
    copy of the key."""
    try:
        done, created = _key_files(access, key_vault=key_vault, copy=copy)
    finally:
        if copy is not None:
            copy.unlink(missing_ok=True)
    update_managed_config()
    ensure_include(access)
    report = Report(
        access,
        template,
        done,
        created=created,
        public=access.public.read_text(encoding="utf-8").strip(),
        fingerprint=fingerprint(access),
    )
    urls = _clone_urls(start, access.template)
    if not urls:
        report.reach.append(UNMAPPED)
    elif created:
        report.reach.append(f"{NOT_CHECKED} until Data Methods registers the new key")
    else:
        _pass_rules(access.instance, start)
        for url in urls:
            try:
                report.reach.append(reach(access, url))
            except Stop as stop:
                report.problems.append(stop.message)
    return report


def _key_files(
    access: Access, *, key_vault: str | None, copy: Path | None
) -> tuple[list[str], bool]:
    """Restore or create the Template Read Private Key and keep its vault copy, ``copy`` when
    the vault holds one: what was done, and whether the key is new."""
    local = access.private.is_file()
    lines: list[str] = []
    created = False
    ensure_directory(access.ssh_root)
    ensure_directory(access.directory)
    if not local and copy is not None:
        restore_from(access, copy)
        lines.append(
            f"Restored the Template Read Private Key from Key Vault secret {access.secret}."
        )
    elif not local:
        new_keypair(access)
        lines.append(f"Created a new Template Read Keypair. {ELSEWHERE}.")
        created = True
    elif line_feeds(access.private):
        lines.append(
            "Rewrote the Template Read Private Key with line feeds only, which Git for Windows' "
            "ssh-keygen reads."
        )

    restrict_file(access.private, private=True)
    ensure_public(access)
    if key_vault:
        if copy is not None:
            if local and not same_key(access.private, copy):
                raise failed(
                    f"The local Template Read Private Key and Key Vault secret {access.secret} don't match. "
                    "Neither copy was changed; recover or rotate the key deliberately."
                )
            lines.append(f"The local key matches Key Vault secret {access.secret}.")
        else:
            save_to_vault(access, key_vault)
            lines.append(
                f"Stored the Template Read Private Key in Key Vault secret {access.secret}."
            )
    return lines, created


def _show(
    screen: Screen,
    instance: str,
    reports: list[Report],
    *,
    single: bool,
    key_vault: str | None,
) -> None:
    """Each template's setup; the request to register a key only for one setup just created."""
    screen.header(instance)
    for report in reports:
        screen.blank()
        if not single:
            screen.print(Text(report.access.template, style="bold"))
        for line in report.done:
            screen.note(line)
        labelled: list[tuple[str, str | Text]] = []
        if report.public is not None:
            labelled += [
                ("Private key:", str(report.access.private)),
                (
                    "Key Vault secret:",
                    f"{key_vault}/{report.access.secret}"
                    if key_vault
                    else "not stored yet: a later setup stores it, once the Client Infrastructure "
                    "Repository's configuration names the Platform Infrastructure Key Vault and "
                    "the vault exists",
                ),
                ("SSH host alias:", report.access.alias),
            ]
        # Reach that passed needs no reading; reach not checked says why.
        labelled += [("Reach:", text) for text in report.reach if text.startswith(NOT_CHECKED)]
        labelled += [("Problem:", text) for text in report.problems]
        if labelled:
            if report.done:
                screen.blank()
            screen.aligned_labels(labelled)
        if report.created:
            # A key setup just created has its public key and fingerprint read.
            assert report.public is not None and report.fingerprint is not None
            show_request(screen, report.access, report.public, report.fingerprint)
        screen.ended(report.access.template, report.seconds)


def show_request(screen: Screen, access: Access, public: str, found: str) -> None:
    """The non-secret request Data Methods registers a new key by."""
    template = access.template.removesuffix(DEVELOPMENT)
    development = access.template.endswith(DEVELOPMENT)
    screen.blank()
    screen.print(Text("Send this non-secret request to Data Methods:", style="bold"))
    screen.aligned_labels(
        [
            ("Platform Instance Key:", access.instance),
            (
                "Template Repository Key:",
                template + (" (development repository)" if development else ""),
            ),
            ("Template Read Public Key:", public),
            ("Fingerprint:", found),
        ]
    )
    screen.note("Data Methods registers the key on that repository and returns its SSH clone URL.")


def _checkouts(start: Path) -> dict[str, Path]:
    """Each Component Repository's checkout, by its template: the map's or, before the instance
    is mapped, the Client Infrastructure Repository checkout the command runs in."""
    try:
        instance = Instance.find(start)
    except Stop:
        infrastructure = unmapped_infrastructure(start.resolve())
        return {INFRASTRUCTURE: infrastructure} if infrastructure is not None else {}
    return {template: mapped.path for template, mapped in instance.components.items()}


def _clone_urls(start: Path, template: str) -> list[str]:
    """The clone URL this template's Component Repository records, when `_checkouts` finds
    one."""
    base = template.removesuffix(DEVELOPMENT)
    checkout = _checkouts(start).get(base)
    record = SourceRecord.read(checkout) if checkout is not None else None
    if record is None or record.template != base:
        return []
    return [record.development_url if template.endswith(DEVELOPMENT) else record.release_url]


def template_url(template: str) -> str:
    """A template repository's plain GitHub address by its key, `<template>-dev` naming its
    development repository."""
    base = template.removesuffix(DEVELOPMENT)
    suffix = DEVELOPMENT if template.endswith(DEVELOPMENT) else ""
    return f"{TEMPLATES}/{base}-template{suffix}.git"


def _listed(start: Path) -> list[dict]:
    """The Membership List's entries, in the Client Infrastructure Repository `_infrastructure`
    finds; none without one."""
    infrastructure = _infrastructure(start.resolve())
    if infrastructure is None or not (infrastructure / COMPONENTS).is_file():
        return []
    return list(membership.members(infrastructure).values())


def _listed_templates(start: Path) -> set[str]:
    """The templates the Membership List names."""
    return {member["template"] for member in _listed(start)}


def _removed_templates(start: Path) -> set[str]:
    """The templates whose every component the Membership List lists `enabled: false`: the
    instance runs nothing of them, so their access is revoked."""
    listed = _listed(start)
    templates = {member["template"] for member in listed}
    running = {member["template"] for member in listed if member.get("enabled") is not False}
    return templates - running


def _mapped_templates(start: Path) -> list[str]:
    """The templates of the Component Repositories the repository map holds, when it's there."""
    try:
        return list(Instance.find(start).components)
    except Stop:
        return []


def _repairs(start: Path, templates: list[str], key_vault: str | None) -> str:
    """The sentence naming the setup that repairs these templates' access: one from the vault for
    mapped templates, else setup by name; empty for none."""
    if not templates:
        return ""
    mapped = set(_mapped_templates(start))
    if key_vault and all(name.removesuffix(DEVELOPMENT) in mapped for name in templates):
        return " `dp-instance template-access setup` repairs them from the vault."
    return " `dp-instance template-access setup <template>` repairs each."


def _no_access_yet(start: Path, access: Access, key_vault: str | None) -> str | None:
    """The problem, naming its first-access setup, for a template the instance has no access to yet: no
    key here, and none in the configured vault."""
    if not key_vault or access.private.is_file():
        return None
    try:
        held = vault_has(key_vault, access.secret)
    except Stop:
        return None
    return None if held else _unheld(access, key_vault)


@dataclass
class _Checked:
    """What check found for one template's access."""

    access: Access
    checks: list[tuple[str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # Each problem with the label of the check it failed, if any, as the screen shows it.
    failed: list[tuple[str, str]] = field(default_factory=list)
    # How many problems name the command that fixes them.
    fixed: int = 0

    @property
    def repairs(self) -> bool:
        """Whether some problem names no command of its own, so setup must repair it."""
        return len(self.problems) > self.fixed

    def fail(self, label: str, *problems: str) -> None:
        """Record problems found by the check ``label`` names."""
        self.problems += problems
        self.failed += [(label, problem) for problem in problems]

    def describe(self) -> dict:
        """Its checks and problems, as the JSON names them."""
        return {
            "template": self.access.template,
            "alias": self.access.alias,
            "problems": self.problems,
            "checks": [text for _, text in self.checks],
        }


def _templates(start: Path, key: str, template: str | None) -> list[str]:
    """The template named, else every one with a key here, and the key the instance reads each
    mapped or listed template with, but for a template whose every component is listed
    `enabled: false`."""
    if template:
        return [_key(template, "Template Repository Key")]
    local = {name for instance, name in key_folders() if instance == key}
    members = set(_mapped_templates(start)) | _listed_templates(start)
    read = {name + (DEVELOPMENT if _on_candidate(start, name) else "") for name in members}
    removed = _removed_templates(start)
    return sorted(name for name in local | read if name.removesuffix(DEVELOPMENT) not in removed)


def _reached(start: Path, key: str, templates: list[str]) -> dict[str, list[str]]:
    """The URLs each template's key is checked against, with Git given the rules reaching them."""
    # A template with no recorded URL is checked at its plain GitHub address, through a rule of
    # its own.
    recorded = {name: _clone_urls(start, name) for name in templates}
    reached = {name: urls or [template_url(name)] for name, urls in recorded.items()}
    own = [
        (f"url.{alias_url(Access(key, name), url)}.insteadOf", url)
        for name, urls in reached.items()
        if not recorded[name] and Access(key, name).private.is_file()
        for url in urls
    ]
    gitops.pass_configuration([*_rules(key, _checkouts(start)), *own])
    return reached


def _key_problems(access: Access) -> list[str]:
    """What's wrong with the public key beside the private key, if anything."""
    try:
        derived = derived_public(access.private)
        if (
            not access.public.is_file()
            or public_identity(access.public.read_text(encoding="utf-8"), str(access.public))
            != derived
        ):
            return [f"{access.public} doesn't match the private key"]
    except Stop as stop:
        return [stop.message]
    return []


def _vault_problems(access: Access, key_vault: str) -> list[str]:
    """What's wrong with the key's copy in the vault, if anything."""
    try:
        copy = vault_copy(access, key_vault)
        if copy is None:
            return [f"Key Vault {key_vault} has no secret {access.secret}"]
        try:
            matches = same_key(access.private, copy)
        finally:
            copy.unlink(missing_ok=True)
        if not matches:
            return [f"the local key and Key Vault secret {access.secret} don't match"]
    except Stop as stop:
        return [stop.message]
    return []


def _has_include(access: Access) -> bool:
    """Whether the user's SSH configuration includes the managed one."""
    return access.user_config.is_file() and any(
        _posix(match.group(1).strip()) == _posix(access.include)
        for match in re.finditer(
            r"(?im)^\s*include\s+(.+?)\s*$", access.user_config.read_text(encoding="utf-8")
        )
    )


def _check_template(
    start: Path, key: str, name: str, urls: list[str], key_vault: str | None
) -> _Checked:
    """One template's key, its vault copy, its SSH configuration and its reach at ``urls``."""
    access = Access(key, name)
    first = _no_access_yet(start, access, key_vault)
    if first is not None:
        checked = _Checked(access, fixed=1)
        checked.fail("", first)
        return checked
    checked = _Checked(access)
    if not access.private.is_file():
        checked.fail("Key:", f"no private key at {access.private}")
    elif windows_line_endings(access.private):
        checked.fail(
            "Key:",
            f"{access.private} holds Windows line endings, which Git for Windows' ssh-keygen doesn't "
            "read. `dp-instance template-access setup` rewrites it.",
        )
        checked.fixed += 1
    else:
        key_problems = _key_problems(access)
        checked.fail("Key:", *key_problems)
        if not key_problems:
            checked.checks.append(("Key:", f"{access.private} and its public key match"))
        if sys.platform != "win32" and access.private.stat().st_mode & 0o077:
            checked.fail("Key:", f"{access.private} can be read by other users")
        if key_vault and not checked.problems:
            vault_problems = _vault_problems(access, key_vault)
            checked.fail("Vault:", *vault_problems)
            if not vault_problems:
                checked.checks.append(("Vault:", f"{key_vault}/{access.secret} matches"))
    problem = (
        effective_problem(access, access.user_config)
        if _has_include(access)
        else f"the SSH configuration has no Include {access.include}"
    )
    if problem:
        checked.fail("SSH:", problem)
    else:
        checked.checks.append(
            (
                "SSH:",
                f"{access.alias} reaches {gitops.TEMPLATE_HOST} on port {gitops.TEMPLATE_PORT} "
                "with only its dedicated key",
            )
        )
    for url in urls if access.private.is_file() else ():
        try:
            checked.checks.append(("Reach:", reach(access, url)))
        except Stop as stop:
            checked.fail("Reach:", stop.message)
            checked.fixed += stop.detail.get("reason") in (SSH_COMMAND, NETWORK, HOST_KEY)
    return checked


def _show_checked(screen: Screen, checked: _Checked) -> None:
    """A template whose access has problems: its name, then each problem by the check it failed."""
    screen.print(
        Text.assemble((checked.access.template, "bold"), ("   failed", outcome_style("failed")))
    )
    for label, text in checked.failed:
        screen.print(Text.assemble("- ", (f"{label} " if label else "", LABEL), text))


def check(
    screen: Screen,
    start: Path,
    template: str | None,
    *,
    instance: str | None,
) -> Result:
    """Check the named template's access, or every template's with a key here and the key the
    instance reads each mapped or listed template with, but for a template whose every component
    is listed `enabled: false`. A development repository's key is named `<template>-dev`."""
    key = _instance_key(instance, start)
    templates = _templates(start, key, template)
    if not templates:
        raise failed(
            f"No template access is set up for {key} on this workstation. Run "
            "`dp-instance template-access setup <template>`."
        )
    key_vault = existing_vault(
        _configured_vault(start), Access(key, templates[0]).secret, _subscription(start)
    )
    screen.header(key)
    reached = _reached(start, key, templates)
    found: list[_Checked] = []
    for name in templates:
        screen.begin(name)
        found.append(_check_template(start, key, name, reached[name], key_vault))
    screen.end()
    report = [checked.describe() for checked in found]
    bad = [checked for checked in found if checked.problems]
    counted = f"{len(found)} template{'s' if len(found) != 1 else ''}"
    screen.blank()
    if bad:
        for checked in bad:
            _show_checked(screen, checked)
        repair = [checked.access.template for checked in found if checked.repairs]
        message = (
            f"Template access has problems for {len(bad)} of {counted}."
            f"{_repairs(start, repair, key_vault)}"
        )
        screen.ending(ERROR, message)
        return Result("template-access check", ERROR, message, {"templates": report})
    message = f"Template access is in order: {counted}."
    screen.ending(NO_CHANGES, message)
    return Result("template-access check", NO_CHANGES, message, {"templates": report})
