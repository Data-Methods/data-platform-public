# dp-instance

`dp-instance` deploys what a Platform Instance's repositories' `main` holds, running each component's
steps in order, and builds each Platform Upgrade. It shows each plan and asks before it changes
the platform. It also manages the instance's secrets and template access. Read a command's section before you run it.

- [Release Manifests](platform-releases/README.md): the current and previous Platform Versions'; every
  release at its tag.

## Requirements

- A workstation inside the instance's private network, such as its Azure Virtual Desktop or
  Bastion VM. Steps stop outside it.
- uv 0.13.5 or newer, Git 2.31 or newer, OpenSSH, the Azure CLI, the GitHub CLI, Terraform,
  `kubectl` and `kubelogin`. No administrator rights. On Windows, install the Azure CLI from its
  MSI, winget or ZIP package, not with pip, pipx or `uv tool`.
- The Azure CLI signed in to the instance's tenant and subscription. On a shared machine, set
  `AZURE_CONFIG_DIR` to this instance's own folder in every shell before `az login`.
- The Operator Baseline, the rights to deploy the platform. At minimum: Owner of the platform's
  resource group, or Contributor and Role Based Access Control Administrator limited to
  non-privileged roles there; Cloud Application Administrator in Microsoft Entra; Project
  Collection Administrators in Azure DevOps; and membership of the instance's Platform Operators
  group. The client grants the first three to you or to a group of its own, never through the
  Platform Operators group.
- The GitHub CLI signed in (`gh auth login`, then `gh auth setup-git`), a Git user name and email,
  and your GitHub account in the instance's Platform Operators team.
- Outbound TCP port 443 to `github.com` and to `ssh.github.com`. Template access is SSH to
  `ssh.github.com` on port 443, so that traffic must pass as SSH, without HTTPS inspection or
  proxying. Port 22 isn't used. The first template access at a terminal asks you to confirm
  `github.com`'s key; its ED25519 fingerprint is
  `SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU`.

## Install

Install the newest `dp-instance`, then start a new shell:

```bash
uv tool install --reinstall "git+https://github.com/Data-Methods/data-platform-public#subdirectory=tools/dp-instance"
uv tool update-shell
```

`dp-instance self update` installs the `dp-instance` a Release Manifest names: in an instance
folder, that of the Platform Version Infrastructure's `main` records; elsewhere, the newest
published. `dp-instance self update --to <version>` reads the release named instead, and
`--to <file>` a Candidate Manifest. On Windows
the install runs once the command ends: wait until the install log it names says it's installed.

Each release names its `dp-instance`. When a release needs another, a command stops before it
changes anything and names `dp-instance self update --to <version>`; `dp-instance status` says so
ahead of time.

### When Windows Blocks A Program

`Access is denied. (os error 5)` as a program starts usually means that a rule of Microsoft Defender refused it: "Block
executable files from running unless they meet a prevalence, age, or trusted list criterion"
(`01443614-cd74-433a-b99e-2ecdc07bfc25`). uv makes small programs on this computer, such as `dp.exe`, and Defender knows
no program made here. Your IT excludes four folders from this one rule:

- your working folder, such as `C:\Users\*\projects`, which holds every checkout and its `.venv`: keep all your
  checkouts under it
- `C:\Users\*\.local\bin`, which holds uv's tools, such as `keyring.exe` and `dp-instance.exe`
- `C:\Users\*\AppData\Roaming\uv` and `C:\Users\*\AppData\Local\uv`, which hold uv's Pythons, tools and builds

Antivirus and every other rule still apply in them, and nothing else the platform uses needs an exclusion. A `*` stands
for one folder, and user variables such as `%USERPROFILE%` don't work. Intune, the Defender portal and Group Policy can
exclude a folder from one rule only; PowerShell excludes it from all of them.

## Set Up

For an instance that is deployed, get the Client Infrastructure Repository's address from
whoever asked for the work. Run `dp-instance setup` with it in a new, empty folder that no sync
client manages.

```bash
dp-instance setup --repository <Client Infrastructure Repository URL>
```

`setup` clones that repository, then every Component Repository its
`config/infrastructure/components.json` lists that isn't here. It shows each checkout's
template, its folder and its GitHub repository, then the components the list names. It lists
the changes to the repository map, `.dp-instance/repositories.json`, under `Changes to the map:`,
and writes it, or says the map is as it was. In a folder already set up, run `dp-instance setup` with no
`--repository`. A Managed Repository is the data engineers' to check out, so `setup`
leaves it alone. On a deployed instance, `setup` ends by naming `dp-instance template-access setup`, which restores the
template keys from the vault.

After you move a checkout, delete its `.venv` and run `uv sync --locked` in it.

To keep `dp-instance`'s own copies out of VS Code's Source Control, put
`"git.repositoryScanIgnoredFolders": ["node_modules", ".dp-instance"]` in the folder's
`.vscode/settings.json`.

## Deploy a New Instance

A new instance starts with the Infrastructure template.

```bash
dp-instance template-access setup data-platform-infrastructure --instance <key>
dp-instance foundation init --repository <URL>
dp-instance foundation plan
dp-instance foundation apply
```

1. `template-access setup` creates the instance's key for the template and prints a request. Send
   it to Data Methods and wait until the key is registered.
2. In a new, empty folder that no sync client manages, `foundation init --repository`
   takes the instance's own repository on GitHub, `https://<host>/<owner>/<name>`, which must
   have no commit yet, or be one a teardown kept for this instance: its `main` names the instance,
   the repository and the template, at the target Platform Version or an older one. It refuses any
   other. It gets the template into a checkout named after that repository, at the newest published Platform Version or the release
   `--to` names, sets the repository as its `origin`, copies the template's sample
   configuration into its `config/`, with the repository's address, commits that on `main` as the
   baseline and writes the repository map. Set each value there and commit it: the instance's
   configuration is the commits after the baseline. On a kept repository, the baseline is one
   commit on top of its `main`, which keeps its `config/`, and the apply takes the repository up
   again.
3. `foundation plan` runs Infrastructure's preflight from the new checkout and stops there
   when it doesn't pass, as with configuration that isn't committed. It then plans Infrastructure's steps, six at a time, through the one its
   initial deployment ends at, `first-push`: the steps before `state-move` with local state, the
   checks they need, and the move of the state into its account. The steps after the move are
   listed by name, planned in their turn. It shows the plan as `dp-instance plan` does and changes
   nothing. It finds the checkout by its template source record, in or under the current folder.
4. `foundation apply` shows the plan the same way and asks once, as `dp-instance apply`
   asks, then applies exactly the plan approved. A step planned in its turn is covered by the
   opening `y` unless it destroys or replaces, which is asked about alone. A check that blocks can
   stop for outside work, such as the network team's: its file says what is needed; at a terminal,
   `r` runs it again once the work is done, or run `apply` again to carry on. It deploys only what
   is committed, and refuses a checkout with changes that aren't.
5. Once `state-move` applies, the same `apply` creates the instance's shared state, the
   `platform-runs` container, takes the run lock and goes on to `first-push`, which pushes `main`.
   A check there stops for the Repository Admin App: store its credential with `dp-instance secret
   set github-repository-admin-app-credentials`, then run `apply` again, which walks only the
   steps after the move, and refuses, naming them, when every one is switched off. Once the
   initial deployment is finished, it keeps this workstation's
   template keys in the Platform Infrastructure Key Vault.
6. `dp-instance apply` deploys everything else and creates each other repository on GitHub.

## Add a Component

A component joins the instance with its entry in `config/infrastructure/components.json`.

```bash
dp-instance component init <template> --repository <URL>
```

`component init` gets the template, at the instance's own release, into a new checkout beside the
others, sets it up, gives it that repository as its `origin` and writes its entry in your
Infrastructure checkout, and adds the checkout to the repository map. Commit the entry on a branch
there. The new checkout's `config/` starts as the template's sample configuration, with the
instance's key, tenant ID and state account and the repository's address filled in. Set the other
values, and commit it to its `main`. Then make the config change that adds the entry, as any other:
the apply creates the repository and pushes `main`. Until GitHub has that `main`, no branch of the
new repository is planned or applied.

A repository a destroy kept for this instance, whose `main` names the instance and the component,
is taken up again: the template goes on top of its `main` as one commit, its `config/` kept, and
the apply adopts it. Until the component is registered, `plan` and `apply` read the checkout's
`main` when it is ahead of GitHub's, and `first-push` fast-forwards GitHub's to it. A repository
with commits that doesn't name them, whose record names no Platform Version, or that is at a
newer Platform Version than the instance's, is refused.

`dp-instance` works only on the components `components.json` lists. `plan` and `apply` refuse a
component that is deployed but missing from the list: list it with `"enabled": false` to destroy
it, or `true` to keep it. A component listed `enabled: false` plans nothing forward: the others
apply without it, then its steps' destroys come at the end, newest first, and its record leaves the
Component Outputs. An enabled component that requires it is refused, naming both.

## Commands

```bash
dp-instance status                           # where the instance stands; changes nothing
dp-instance setup                            # clone the repositories missing here, and map them
dp-instance setup --repository <URL>         # in a new folder: clone the Infrastructure repository first
dp-instance preflight                        # each component's own checks of this workstation
dp-instance preflight --to <version>         # the checks of that release's templates
dp-instance prepare --to <version>           # build an upgrade here and show it; writes nothing else
dp-instance prepare --to <version> --open-prs   # also push platform-<version> and open its pull requests
dp-instance plan                             # plan main; changes nothing
dp-instance plan --to <version>              # plan an upgrade as prepare builds it
dp-instance plan --branch <name>             # plan a pushed branch in place of main
dp-instance plan --branch <name> --update-prs          # also write the plan on its pull requests
dp-instance plan --step <component/step>     # plan one step alone, as things stand
dp-instance plan --component <key>           # plan one component's steps alone
dp-instance apply                            # plan every step, ask, then apply main as merged on GitHub
dp-instance apply --component <key>          # plan and apply one component's steps alone
dp-instance apply --step <component/step>    # plan and apply one step alone
dp-instance destroy --step <name> | --component <key> | --instance   # destroy steps, components or the instance
dp-instance foundation init|plan|apply         # deploy a new instance's Terraform state account
dp-instance foundation destroy                # remove the Foundation, last
dp-instance component init <template> --repository <URL>   # get a joining component's template, and list it
dp-instance template-access setup|check      # set up or check this workstation's template access
dp-instance secret list [<name>]             # every secret, or one, the day it last changed and its state
dp-instance secret set <name>                # replace the values you supply of one secret
dp-instance secret reload [<name>]           # restart what reads a secret changed in Key Vault
dp-instance secret rotate <name>             # replace a platform-generated secret
dp-instance unlock <run>                     # clear the run lock a hung command holds
dp-instance self update [--to <version>]     # install the dp-instance a Release Manifest names
dp-instance --version                        # the installed dp-instance version
```

```text
$ dp-instance --version
dp-instance 13.0.0                                    # a published release's
dp-instance 13.0.0 (1a2b3c4, unpublished)             # a candidate's, from the Development Repository
```

A command's first line names the instance. Its second says what the platform runs, such as
`Platform 2026.9.0`, from what each component applied: where it stands and where it
is going while an upgrade is part applied, such as `Platform 2026.8.0, upgrading to 2026.9.0`, or
`Platform not applied yet` or `Platform unknown`. Its third says what the command works on, with
the release it goes to when the line above doesn't end with it. `preflight` and the commands that
work on no release don't say what the platform runs.

`dp-instance status` names the Platform Version the instance's repositories record on `main`, under
`On main:`, when it isn't what the platform runs:

```text
Platform 2026.11.0
Platform 2026.11.0-rc.3                               # a candidate
Platform 2026.11.0-rc.3, published as 2026.11.0       # a candidate that became the release unchanged
Platform 2026.10.0, upgrading to 2026.11.0            # an upgrade merged in part
```

A candidate is a pre-release of its Platform Version: `2026.11.0-rc.1`, `2026.11.0-rc.2`, then
the release, `2026.11.0`, at the same commits. Its branch is `platform-2026.11.0-rc.2`. A
template on a source shows under Sources: `data-platform-iot at main (5d6e7f8)`, or
`data-platform-iot at 1a2b3c4, from feature/xyz, by <login>; main is at 5d6e7f8`. On an instance
whose every template is at a source, the second line says `Template sources`.

It says where the instance stands. While another command holds the run lock,
it says what the platform ran as that command started, and that `dp-instance unlock <run>` clears
the lock, for if that command hangs. Two lists say what is left, in the order to do it:

- `To merge and release:` each open pull request of a `platform-` branch, with who opened it, and
  each Adoption PR.
- `To apply, with dp-instance apply:` by repository, each commit merged and not applied, the
  components an apply left, those not deployed, and each component that reads an output that
  changed since.

With neither, it says `Nothing to apply, merge or release.`, or what it couldn't read. While any component is behind `main`, it
names the checks the last apply here stopped at and went past. It shows this workstation's last run
only when it stopped, failed or still runs, and tells a run still under way from one whose
command ended without finishing.

```text
example
Platform 2026.9.0
dp-instance 11.0.0

To merge and release:
- Merge and release the Adoption PR: https://github.com/example/data-platform/pull/12
Dagster's runs may be held, so no data loads, until the pipelines repository's Adoption PR is merged and released: do both soon.

To apply, with dp-instance apply:
data-platform-infrastructure
- Raise the workloads pool (#921)
- only data-engineering is left to apply
data-platform-iot
- iot reads infrastructure/key_vaults, which changed

Repositories and components:
data-platform-infrastructure   1.0.38
- infrastructure
- data-engineering

data-platform-iot   1.0.12
- iot
```

`plan`, `apply` and each plan comment list, under `Merged, not applied:`, each commit of `main`
since the platform applied that repository, however it was merged, so merges can be batched.

`dp-instance preflight` runs each component's checks of this workstation: its tools, its sign-in
and its access. It runs them with `main`'s code, or with `--to <version>` with that release's
templates, before you prepare it; with `--to` it also checks that Git has a user name and email.
It changes nothing and holds no run lock, so it runs beside any command, signed out or before the
state account exists. `prepare`, `plan` and `apply` run no preflight; `foundation plan` runs
Infrastructure's.

## Make a Change

A Platform Instance runs what its repositories' `main` holds. Three commands change it:

- `dp-instance prepare` builds a Platform Upgrade on your workstation and shows it.
- `dp-instance plan` shows what a change would do in the cloud.
- `dp-instance apply` deploys `main`.

Nothing leaves your workstation unless you ask: `prepare --open-prs` pushes and opens pull
requests, `plan --update-prs` writes the plan on them. Nothing is deployed until it is merged.
`dp-instance` reads branches from GitHub, never from a checkout, so push first.

To make a change, follow the Infrastructure repository's own guide, in its `docs/deployment/`:
`config-changes.md` for a configuration change or a new component, `platform-upgrade.md` for an
upgrade. This section says what each command does.

### What To Change

`prepare` and `plan` take the same target, `--to <version>`: a Platform Release.

`plan --branch <name>` plans a branch of the instance's repositories, each repository without it
at `main`. `plan` and `apply` take `--component <key>` or `--step <name>` to narrow them.

### Branches

- **Yours** are ordinary git: configuration in the instance's repositories.
- **`dp-instance`'s** are named from the target: `platform-<version>` for an upgrade, one open per
  repository. You review and merge their pull requests. A person commits only values under `config/` to a
  `platform-` branch, and `prepare` keeps those commits; any other commit there stops `prepare` before any push.

### A Configuration Change

```bash
git switch -c tune-workers                   # in each of the instance's checkouts you change
# edit config/<component>/, then: uv run --locked dp-<component> config check
git commit -am "Tune the workers"
git push -u origin tune-workers              # then open the pull request, in each
dp-instance plan --branch tune-workers --update-prs    # the plan, on each pull request
# review and merge the pull requests, together
dp-instance apply
dp-instance plan                             # ends with no changes
```

Use one branch name in every repository you change.

### A Platform Upgrade

```bash
dp-instance self update --to <version>
dp-instance preflight --to <version>
dp-instance prepare --to <version>           # optional: what changes in each repository, nothing written
dp-instance prepare --to <version> --open-prs   # pushes platform-<version> and opens its pull requests
dp-instance plan --to <version> --update-prs    # the plan, on each pull request
# review and merge the pull requests, together
dp-instance apply                            # stops for any work outside the platform, and opens the Adoption PR
# the data engineers merge and release the Adoption PR
dp-instance plan                             # ends with no changes
```

Run `prepare --to <version>` for the next required stop once `main` is applied; its release notes,
which `prepare` copies into its run's `notes/` folder and links from each pull request, say what
changed.

`prepare` builds in its own copy of each repository, from `main` as GitHub holds it: the
repository's `upgrade`, which rewrites its record to name the target even where its template
commit is the same, then each of its components' `migrate`, committing what each wrote. It
names each file restored over your edit, or removed with it, then each repository's commits and
the files it changes. With `--open-prs` it pushes the branch and opens one pull request per
repository, or updates those open. It closes your own open pull request of another `platform-`
branch in each repository it pushes to, and of its own branch in a repository the target leaves
as it is. Running it again updates them. It runs no step and plans nothing. While a Platform
Upgrade is merged in part, `plan` and `apply` stop, naming it: merge its remaining pull requests,
or run its `prepare … --open-prs` again, which builds the rest.

When a release leaves out a template the instance has, `prepare --to` stops until its components
are switched off with `enabled: false` and applied on the current release, their entries deleted
from `components.json` and `dp-instance setup` run. Its repository is left as it is.

### A Component Joining

```bash
dp-instance component init data-platform-iot --repository https://github.com/<owner>/<instance>-data-platform-iot
# Infrastructure checkout: commit the new entry in config/infrastructure/components.json on a branch, push, open its pull request
# the new checkout: set your values in config/ and commit them to its main
dp-instance plan --branch add-iot --update-prs
# review and merge the pull request
dp-instance apply                            # creates the repository, pushes its main and deploys the component
```

`component init` takes the template at the instance's own release; see [Add a
Component](#add-a-component).

## Plan

`dp-instance plan` plans every step of `main` as GitHub holds it and changes nothing. With `--to`
it builds the target as `prepare` does, in its own copies, and plans that; with `--branch <name>`
it plans that branch in each repository that has it, every other at `main`. When `main` has
commits a branch lacks, a note names them: the plan shows them undone. It writes its plan to a run
of its own. It shows what `apply` shows before its question, in this order: each step whose plan
changes something, with its counts in Terraform's words and its plan's file; each deferred deploy
step, which can destroy or replace things this plan can't show yet; under `Plan Summary:`, the
steps counted by outcome, deploy steps and checks apart; then the checks that didn't pass, those
that block first, each with its count of items and its file; and each step in error. A step is
named with its place in the run first, `[58] data-engineering/snowflake`, which its plan file
starts with, wherever a run names it; `--step` takes the name after the place. A check that didn't
pass is `not passed, blocking` or `not passed, non-blocking`, in the same words and colours
wherever it shows.

```text
Step Change Details:

[51] data-engineering/data-storage
- 1 output to change
- plans/051-data-engineering-data-storage.txt

Deferred Steps, planned in their turn:
Deferred steps can destroy or replace things this plan can't show yet.
The apply asks about each destroy in its turn.
- [58] data-engineering/snowflake
- [66] data-engineering/dagster
- [71] data-engineering/managed-repository-sync-and-pr

Plan Summary:
Planned 112 steps: 108 deploy steps, 4 checks.

Deploy steps:
    1  with changes
    3  deferred
  104  with no changes

Checks:
    1  deferred
    2  passed
    1  not passed, non-blocking

Remaining items from non-blocking check failures:

[17] infrastructure/monitoring-dns-check   not passed, non-blocking
- 17 of 17 items not passed
- handoffs/infrastructure/monitoring-dns-check.md
```

`plan --update-prs` also writes the plan in a comment on each open pull request of the target or
branch, with what is merged and not applied: one comment per person per pull request, kept up to
date, written only while each pull request holds exactly what was planned.

## Apply

Merge a branch's pull requests together in GitHub, then run `dp-instance apply`. It works from
`origin/main` in its own copy. It refuses while a Platform Upgrade is merged in part.

1. It plans every step, as `plan` does, and saves each deploy step's plan under
   `.dp-instance/runs/<run>/plans/`. A step behind a step with changes is deferred, planned in its
   turn; one behind a blocking check that didn't pass is blocked; one behind a step in error is
   held. An error there applies nothing, and so does a blocked step: the apply lists each blocking
   check that didn't pass, with its count of items and its file, and ends. At a terminal, a step
   that ends on a sign-in to renew asks first (A Sign-In To Renew).
2. It shows the plan as `plan` does, then asks once about the steps listed, each counted once.
   Above the question, `These destroy or revoke:` lists each thing a change destroys, replaces or
   revokes under its step, or `can't say which` for a step that doesn't name them. `These change
   nothing and ask you to confirm:` lists each step that only asks you to confirm something the
   platform can't check, such as work another administrator did: `y` says it's true. Each step's
   plan file names every address it changes. `y` applies, `n` applies nothing.

   ```text
   Step Change Details:

   [51] data-engineering/data-storage
   - 1 output to change
   - plans/051-data-engineering-data-storage.txt

   Deferred Steps, planned in their turn:
   Deferred steps can destroy or replace things this plan can't show yet.
   The apply asks about each destroy in its turn.
   - [58] data-engineering/snowflake
   - [66] data-engineering/dagster
   - [71] data-engineering/managed-repository-sync-and-pr

   Plan Summary:
   Planned 112 steps: 108 deploy steps, 4 checks.

   Deploy steps:
       1  with changes
       3  deferred
     104  with no changes

   Checks:
       2  deferred
       2  passed

   Apply the 4 steps above, 3 of them deferred?
   y apply    n apply nothing
   ```
3. The steps apply in order. Each step with changes applies exactly the plan you approved, and
   shows once, as it ends: its name, how it ended and its time, then its plan's counts, and why
   when it didn't pass or is held back. No saved plan is left once the apply ends.

   ```text
   [12] infrastructure/networking   applied   12.7s
   - 1 to add

   [13] infrastructure/foundation-network-check   passed   2.4s
   - 4 of 4 items passed
   - handoffs/infrastructure/foundation-network-check.md
   ```

Approval is the call of the person accountable for the instance. Stop and ask about any destroy
(`-`) or replace (`-/+`) of data, or a change the release notes don't explain.

`apply --auto-approve` asks nothing for a change that destroys nothing, and stops at a destroy or
replacement. With `--approve-destroys` too it goes through each one the plan names, shows them
under `These destroy or revoke:` and lists them in the run's record as `approved_destroys`.
Neither answers a step that asks you to confirm something: without a terminal, the apply stops at it.

While the steps apply:

- A deferred step, or one a step it depends on deferred, is planned in its turn. A change that
  destroys nothing applies, covered by the opening `y` as by `--auto-approve`. One that destroys
  or replaces asks again, `<step> destroys or revokes something, so it asks again.`, showing that
  step and what it destroys in the same shape, and so does a step that asks you to confirm
  something. With no change it passes. A step still deferred holds back the steps that depend on it.
- A step whose plan changed since it was saved, as a plan that reads the time does, ends the apply
  in error. Run `dp-instance apply` again: it plans the step again and asks.
- A check runs in its turn when a step it depends on changed something, the live line saying
  `Checking <check>`. At a terminal, without `--auto-approve`, a check that blocks and doesn't pass
  shows only that check and offers `r retry    q stop`: `r` runs that check again once the work is
  done, the answers' line becoming `retrying...`, and the apply goes on if it passes. Otherwise the
  apply ends there, nothing after it applied, listing the check under `Stopped at a blocking
  check:`. A check that blocks and is its component's last step holds no step back: the components after it apply, `r` is offered once they have, and the apply ends with exit
  code 2, naming the check, while it doesn't pass. A check that doesn't block holds nothing back; the
  apply ends listing it under `Remaining items from non-blocking check failures:`.
- A step whose apply fails ends the apply there, unless it ended on a sign-in to renew.

Each component's applied commit is recorded once its last step is done. One that stops leaves
nothing behind but the platform and how it stopped, which `status` shows: run `dp-instance apply`
again.

Never stop a run while a step applies. Ctrl-C reaches the component, which ends once Terraform
finishes what it started; a second Ctrl-C stops it at once. Closing the terminal, or losing the SSH
session, does as a first Ctrl-C does on macOS and Linux; on Windows, closing the window stops
everything within seconds, so keep it open. Never force-kill `dp-instance` while a step applies: on
macOS and Linux Terraform then dies too, and what it made may be missing from its state. Ctrl-C at a
question stops the apply, exit code 2, applying nothing more. A run that stops can leave Dagster's
runs held, so no data loads: run `dp-instance apply` again promptly.

When an apply opens the Managed Repository's Adoption PR, its Production Data Engineers merge it,
which deploys Integration, where the instance has it, and release it, which deploys Production.
Dagster's runs may be held, so no data loads, until then: do both soon. The upgrade is complete once
it is released and `dp-instance plan` ends with no changes. The next Platform Version can be
prepared only once the Adoption PR is released; a fix release of the one it is on goes onto the open
Adoption PR, and a config change goes on meanwhile. One that can't pass its checks can be closed:
the next apply opens it again.

### A Sign-In To Renew

A step can end because a sign-in needs renewing: the Azure CLI's, or Azure DevOps refusing the Azure
CLI's sign-in partway through a run. At a terminal, `apply`, `destroy` and the `foundation` commands
wait there, with `--auto-approve` too. The step says what to run:

```text
[33] infrastructure/package-registry   error   41.2s
- Azure DevOps refused the Azure CLI's sign-in at https://dev.azure.com/example, seen in the apply. In
  order: Re-evaluate permissions in Azure DevOps, `az account clear`, `az login`.

Renew the sign-in in another terminal, then retry the step.
r retry    q stop
```

Do what it names, in that order; the commands run in another terminal, with the same
`AZURE_CONFIG_DIR` if you set one. `az login` alone keeps a token Azure DevOps refused, and
`az account clear` removes it. Then press `r`. The answers' line becomes `retrying...`, and the step
is planned again, or a check runs again. A change that destroys nothing applies, covered by the
opening `y` as by `--auto-approve`; one that destroys or replaces asks again, such as a resource the
failed apply left tainted. A step that ends on a sign-in again asks again, naming what to run, such
as `az account set --subscription <subscription>` when `az login` selected another subscription. `q`
ends the apply there, exit code 1.

In the first plan, the steps that end on a sign-in are shown together and asked about once; `r`
plans them again with every step held behind them, then the plan is shown and asked about as usual.
A first plan with any other error applies nothing.

`plan`, `--json` and a run without a terminal never ask: they end at the sign-in, naming what to
run.

## One Component

`dp-instance plan --component <key>` plans one component's steps alone, and `dp-instance apply
--component <key>` plans and applies them. The key is the component's in
`config/infrastructure/components.json` as enabled, such as `datahub`, deployed or not, as after
`destroy --component`. A key the list doesn't hold is refused, listing the keys it takes, and so
is one listed `enabled: false` that isn't registered.

The component's steps read what the components before it have published, and none of theirs is
planned. A step whose input isn't published ends in error, naming the component to publish it. A
line names each component it reads from whose applied commit isn't `main`'s, and each one
recorded as behind an output:

```text
datahub reads infrastructure, applied at 1a2b3c4, behind main; planned against what it has published.
```

`plan --component` takes `--branch` as `plan` does. Its plan is the component's alone, and no pull
request takes it.

`apply --component` ends naming each component that reads an output it changed, under `Behind
<component>, whose outputs changed:`. `status` lists each of those to apply, from every
workstation, with the output it reads, until it is applied, alone or by `dp-instance apply`. Before
its first step applies, it records every component that reads from it, and keeps that record when it
ends before its outputs are compared, as after Ctrl-C: `status` then says the component they read
may have changed, and the apply says so in one line.

An upgrade to a Platform Version, and the Completion Check that ends it, `dp-instance plan`
ending with no changes, are always the whole platform. `apply --component` refuses while any
component last applied another Platform Version than its repository's `main` is on, or one it
can't read, and names `dp-instance apply`. A fix release leaves a repository whose template it
doesn't change on the Platform Version before it, which refuses nothing. The run lock names the
component, as `dp-instance apply --component datahub`.

`dp-instance apply --step <component/step>` plans and applies one step alone, as `apply
--component` does its component's steps, and refuses what that refuses; a name that is no step's
is refused as `plan --step` refuses it. It records no applied commit, so its component stays to
apply until `apply --component` or `apply` applies it whole. The run lock names the step.

`plan --step` and `apply --step` take a step as a run names it, as
`--step infrastructure/kubernetes`, or its last part alone, as `--step kubernetes`, when only one
step of the instance has it; one several steps have is refused, listing their names.

## Destroy

`dp-instance destroy` removes what the platform made, newest first. It takes one of:

```text
dp-instance destroy --step kubernetes [--step ...]
dp-instance destroy --component datahub [--component ...]
dp-instance destroy --instance
```

- `--step NAME` destroys that step, named as `plan` and `apply` take it, `component/step` or its
  last part alone when only one step has it. A Foundation step is refused: only `foundation
  destroy` removes it.
- `--component KEY` destroys every step of the component but its Foundation steps, and removes its
  record from the Component Outputs. Its Component Repository and each Managed Repository it made
  stay on GitHub with their content, forgotten: the next apply takes them up again. It is refused,
  before anything
  is planned, while another deployed component reads its outputs, naming each and the command that
  destroys them with it. When each such read is declared not required, through a dependency the
  reader declares optional, and no component listed enabled requires it, it also says to list the
  component `enabled: false` in `components.json`, which its readers run without.
- `--instance` destroys every component, and every Infrastructure step but the Foundation's: the
  resource group, network, state account, Platform Infrastructure Key Vault, repository and access.
  It doesn't destroy a step its configuration switches off.

`--step` and `--component` may be given together. It plans each step's destroy, shows every
destroy in one list with each step left standing that reads what it would destroy, and asks about
them together, then again about each destroy it can only plan in its turn. A step left standing
that reads a destroyed output fails its next plan until what it reads comes back, or is destroyed
too.

```text
Left standing, these read what it destroys:
- data-platform-infrastructure/data-engineering/state-databases: infrastructure/postgres_server
- data-platform-infrastructure/datahub/database: infrastructure/postgres_server
```

`--approve-destroys` answers yes, at a terminal or without one, to each destroy that names what it
removes. One that doesn't, or that asks you to confirm something, still asks, and without a
terminal the destroy stops at it.

It refuses while an upgrade is merged in part, and before the initial deployment has moved the
Terraform state into its account. It takes the run lock, as `apply` does. A sign-in to renew asks as on
`apply`.

A check whose outside work the destroy undoes, such as the hub's DNS records, stops the destroy
where it falls and lists that work, as an apply's check does, even one that doesn't block an
apply: the destroys after it would fail; `r` runs it again once it is done. The first plan lists
the work of every such check: those due now, and under `Deferred checks, not passed as things
stand, due in their turn:` each one due later, with the step it goes after and `keep until this
check stops the run`. A check that couldn't be planned ahead says why, such as its error, and
where the run log is. Prepare all of the work at once, but do each part only when its
check stops the destroy: the destroys before a check may still need what it removes, such as a
name the workstation resolves.

### The Foundation

```text
dp-instance foundation destroy
```

`foundation destroy` removes the Foundation once nothing else is deployed. It refuses, naming what
is left and the command to run first, `dp-instance destroy --instance`, while any component other
than Infrastructure is registered in the Component Outputs or a step of Infrastructure outside the
Foundation publishes outputs. It destroys the Foundation's steps after the move while the state
is still in its account, then moves the Terraform state back into the checkout, the reverse of
`state-move`, releases the run lock, which is in the state account, and destroys the steps before
the move, newest first, each through its own destroy: the Key Vaults' purges the
deleted vaults. It plans, shows and asks as `destroy` does, with the same flag. Its report
shows the steps before the move too, planned from the state in its account, so one question covers
the whole teardown; each plans again once the state is back, and a plan that differs from the one
shown is asked about again. Stopped part way, run it again: once the state is back in the checkout
it destroys only what is left.

The Client Infrastructure Repository stays on GitHub with its content, forgotten; its rulesets
are deleted. `foundation init` and `foundation apply` take it up again.

To remove a component for good, set its `enabled` to `false` in
`config/infrastructure/components.json` and make the change, as [A Configuration
Change](#a-configuration-change) shows: its readers are planned without it first, then it is
destroyed.

Once an instance runs no component of a template, Data Methods revokes its access to that
template. Then delete the template's read key from the Platform Infrastructure Key Vault, the
secret `dm-template-read-<template>`.

Coming back is `dp-instance apply`, with the configuration unchanged. A name Azure still holds,
such as a PostgreSQL server's for 5 days, means waiting or choosing a new name in the
configuration.

## Several Operators

The shared state holds what every workstation needs: the run lock and the components an apply of
one left behind.

- Different components: each person applies their own; neither touches the other's.
- `prepare` and `plan` hold no run lock: each builds in its own copies, fetched again each run.
  `apply` and the `secret` commands take turns.

## Secrets

The secret commands run each component's own, from `main` as merged on GitHub in copies of their
own, never the ones an apply runs from, so a secret that the release being applied adds is found. A rotation, with the readers it
restarts, and each secret's restarts are shown and asked for, one secret at a time. A yes goes
ahead with what was shown. `--auto-approve` goes ahead without asking, a rotation included, and
the old value stops working.

`dp-instance secret set <name>` writes the fields a person supplies to Key Vault. At a terminal it
asks for each field, a key or certificate by its file's path, typed or dragged into the terminal.
`--file FIELD=PATH` reads a field from a file instead, any field, and
`--value FIELD=VALUE` gives a field that isn't secret; a secret field never takes `--value`, so no
secret is left on the command line. Each option repeats, one field each. A file is read as UTF-8,
without a byte-order mark; one for a field typed at a prompt also without its last line ending.

```bash
dp-instance secret set datahub-oidc --file client_secret=./client-secret.txt --auto-approve
```

With every field given, it asks only about the readers it restarts, which `--auto-approve`
approves, and never about another command's run lock: giving the values is the intent to set them.
Without a terminal, a field not given ends the command, naming it. The check's file names the environment variables that can supply a secret instead.

`dp-instance secret list` shows the day, in UTC, each secret last changed; with `--json`,
`version_created` has the time. A secret with no version in its vault, one the environment supplies, or one
whose component's release doesn't say, has no date.

### A Quarterly Access Review

1. **Groups:** the members of each Entra group under `entra_groups` in Infrastructure's
   `config/infrastructure/platform_foundation.json`. Remove whoever left or changed work.
2. **GitHub:** the members of the teams with access to the instance's repositories, and any person added to one directly.
3. **Snowflake:** who holds each of the platform's roles, the administrator role first.
4. **Azure:** who holds Owner, Contributor or Role Based Access Control Administrator on the platform's resource group.
5. **Secrets:** the dates in `dp-instance secret list`. A secret with several fields can hold a
   value older than its date, since changing one field keeps the others. Replace each one older than your policy
   allows, with `secret rotate` or, for one you supply, `secret set`.

## How a Command Ends

A command ends one of three ways, as Terraform does:

- **No changes:** exit code 0.
- **Changes:** exit code 2, when something is left, such as a decision to approve, values only a
  person supplies, or outside work the run waits on.
- **Error:** exit code 1, wrong usage and a sign-in to renew included.

A command that planned a change ends 2, so a shell's `&&` stops after it. So does `prepare` while
a change is left to push or a pull request to merge.

A command ends with a sentence saying how it ended, then, when it keeps one, its run record and the
command's time:

```text
Applied.

Run record: .dp-instance/runs/20261118-234837-apply/
Time: 12m 4s
```

A plan names only an error there, since its report says the rest. The run's `run.json` keeps the
result; an apply's also lists the steps it applied, the check it stopped at and those it went past.
Under `steps`, each step's plan has its `seconds`, `started_at` and `ended_at`, local times to the
second, and `slot_wait`, the seconds it waited for one of the six plans run at once; a step not
started has the last three null.

An error is said once, in the ending, with any command only you can run, such as a sign-in to
renew. A step that fails names the run's `log.txt`, which holds what the step printed. A check
that didn't pass is listed with its count of items and its file. Under **Waiting on:**, the
ending lists the operator's own work, such as an Adoption PR left to merge or release.

Each check that ran writes its file, `.dp-instance/runs/<run>/handoffs/<component>/<check>.md`:
its name, when it ran and its counts; what every item shares, once; then the items not passed,
those flagged, those not checked and those passed. Each item says what it is, what was found, who
does it, somebody outside the platform or the platform itself, and the exact values it needs. The
screen names a file of the run by its path in the run's folder, `handoffs/<component>/<check>.md` or
`plans/<step>.txt`. An item flagged is a fault that holds nothing back: a check with one shows as
`flagged`, and the plan and the apply list it under `Flagged by checks, holding nothing back:`. Read
it, and have it put right. An item not checked is outside work nothing can check: a check with one
is counted as `not checked`, never as passed, and holds nothing back. Make sure the work is done.
Pass the file to whoever holds the rights; how to do the work is that system's own process.

## The Run Lock

`apply`, `destroy`, `component init` and the `secret` commands hold the instance's run lock while they
run. `foundation apply` and `foundation destroy` hold it while the Terraform state is in its account,
where the lock is. At a terminal they wait while another command holds it, naming who and since
when; without one, or with `--json`, they refuse. The `secret` commands don't wait: at a terminal
they ask whether to go on beside it, and `secret set` with every field given goes on without
asking, so it can answer an apply that waits for a value.

Before the initial deployment has made the state account, all but the `foundation` commands refuse. With
no `platform-runs` container in the account, they and `unlock` refuse, naming the container and the
account and giving the `az storage container create` command that creates it.

Every other command holds no lock, so `status`, `plan` and `prepare` run while someone applies, and
`status` says who holds it. A command that crashes releases the lock within a minute.
`dp-instance unlock <run>` clears it, only for a command that hangs while its process is alive.

## Troubleshooting

- **A command names `dp-instance self update` or an install:** run it, then your command again.
- **`os error 1224` on Windows:** another program, such as an antivirus scan, held a file open
  while uv installed. `self update` tries again on its own. If the install still fails, run the
  install line again in a new shell.
- **Git can't use the template aliases on Windows,** such as with a `HOME` outside your user
  profile: `template-access setup` and `check` stop and name the command that has Git run Windows'
  OpenSSH, `git config --global core.sshCommand "C:/Windows/System32/OpenSSH/ssh.exe"`.
- **uv certificate errors behind a proxy:** set `UV_NATIVE_TLS=1`.
- **Azure DevOps refuses after you activate a role:** re-evaluate your permissions in its User
  settings, Permissions.
- **A path is too long on Windows:** move the folder near the drive root, or turn on Windows long
  paths and run `git config --global core.longpaths true`.

## For Agents

Every command takes `--json`: it prints one JSON object per line on stdout, the last one its
result, and asks nothing. Run commands in the background, never under a timeout. Without a
terminal, each step prints as it finishes, and a line says what is under way whenever nothing has
printed for 30 seconds. What a command prints is also in its run's `log.txt`.

Bring each change and its plan file to the accountable person, and use `--auto-approve` or
`--approve-destroys` only when the accountable person says so. Nothing else approves a change: no ID
and no environment variable. The components `dp-instance` runs never prompt.

A script reads the exit code for how a command ended, and the result's `status` for which stop it
is:

| Exit code | Result `status` | What the result carries |
| --- | --- | --- |
| 0 | `no-changes` | `message` and, for a plan with nothing to plan, `reason` (`nothing-to-plan`) |
| 1 | `error` | `message` and, for a run's error or wrong usage, `reason` (`usage` for wrong usage) |
| 2 | `changes` | `left`: each thing left, with its `entry`, its `kind` (`change`, `deferred`, `check` or `question`) and its `summary` |
