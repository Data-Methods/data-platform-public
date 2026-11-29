# dp-instance

`dp-instance` makes every change to a Platform Instance, an upgrade or a Configuration Change:
it prepares the change as pull requests, then applies it once they merge, running each
component's steps in order. It shows each plan and asks before it changes the platform. It also
manages the instance's secrets and template access. Read a command's section before you run it.

- [Release Manifests](platform-releases/README.md): one per Platform Version.
- [Linux Bastion VM](tools/bastion-vm-linux/README.md): a private Linux VM for platform work.

## Requirements

- A workstation inside the instance's private network, such as its Azure Virtual Desktop or
  Bastion VM. Steps stop outside it.
- uv 0.13.5 or newer, Git 2.31 or newer, OpenSSH, the Azure CLI, the GitHub CLI, Terraform,
  `kubectl` and `kubelogin`. No administrator rights. On Windows, install the Azure CLI from its
  MSI, winget or ZIP package, not with pip, pipx or `uv tool`.
- The Azure CLI signed in to the instance's tenant and subscription. On a shared machine, set
  `AZURE_CONFIG_DIR` to this instance's own folder in every shell before `az login`.
- The Azure rights to deploy the platform.
- The GitHub CLI signed in (`gh auth login`, then `gh auth setup-git`), a Git user name and email,
  and your GitHub account in the instance's Platform Operators team.

## Install

Install the newest `dp-instance`, then start a new shell:

```bash
uv tool install --reinstall "git+https://github.com/Data-Methods/data-platform-public#subdirectory=tools/dp-instance"
uv tool update-shell
```

In an instance folder, `dp-instance self update` installs the newest version that runs the
Platform Version `main` records, and never one older than yours; elsewhere, the newest.
`dp-instance self update --to <version>` installs an exact one. On Windows the install runs once
the command ends: wait until the install log it names says it's installed.

Each release names the oldest `dp-instance` that runs it. When a release needs another
`dp-instance`, a command stops before it changes anything and names the version; `dp-instance
status` says so ahead of time.

## Set Up

For an instance that is deployed, get the Client Infrastructure Repository's address from
whoever asked for the work. Run `dp-instance setup` with it in a new, empty folder that no sync
client manages.

```bash
dp-instance setup --repository <Client Infrastructure Repository URL>
```

`setup` clones that repository, then every Component Repository its
`config/infrastructure/components.json` lists that isn't here. It shows each checkout's
folder, its template and its GitHub repository, then the components the list names, and asks
before it writes the repository map, `.dp-instance/repositories.json`; without a terminal,
`--auto-approve` writes it. A Managed Repository is the data engineers' to check out, so `setup`
leaves it alone. On a deployed instance, `setup` ends by naming `dp-instance template-access setup`, which restores the
template keys from the vault: on a candidate's commits, the development repositories' keys,
storing this workstation's when the vault holds none.

After you move a checkout, delete its `.venv` and run `uv sync --locked` in it, with the extras
its own docs use, such as `--extra workspace` in the Managed Repository.

## Deploy a New Instance

A new instance starts with the Infrastructure template.

```bash
dp-instance template-access setup data-platform-infrastructure --instance <key>
dp-instance initial-deployment init --repository <URL>
dp-instance initial-deployment plan
dp-instance initial-deployment apply
```

1. `template-access setup` creates the instance's key for the template and prints a request. Send
   it to Data Methods and wait until the key is registered.
2. In a new, empty folder that no sync client manages, `initial-deployment init --repository`
   takes the instance's own repository on GitHub, `https://<host>/<owner>/<name>`, which must
   have no commit yet: the platform adopts it only while it is empty. It gets the template into a
   checkout named after that repository, at the newest published Platform Version or the one
   `--to` names, sets the repository as its `origin`, copies the template's sample
   configuration into its `config/`, with the repository's address, commits that on `main` as the
   baseline and writes the repository map. Set each value there and commit it: the instance's
   configuration is the commits after the baseline.
3. `initial-deployment plan` runs Infrastructure's preflight from the new checkout and stops there
   when it doesn't pass, as with configuration that isn't committed. It then plans Infrastructure's steps, six at a time, through the one its
   initial deployment ends at, `first-push`: the steps before `state-move` with local state, the
   checks they need, and the move of the state into its account. The steps after the move are
   listed by name, planned in their turn. It shows the plan as `dp-instance plan` does and changes
   nothing. It finds the checkout by its template source record, in or under the current folder.
4. `initial-deployment apply` shows the plan the same way and asks once, as `dp-instance apply`
   asks, then applies exactly the plan approved. A step planned in its turn is covered by the
   opening `y` unless it destroys or replaces, which is asked about alone. A check that blocks can
   stop for outside work, such as the network team's: its file says what is needed; at a terminal,
   `r` runs it again once the work is done, or run `apply` again to carry on. It deploys only what
   is committed, and refuses a checkout with changes that aren't.
5. Once `state-move` applies, the same `apply` creates the instance's shared state, the
   `platform-runs` container, takes the run lock and goes on to `first-push`, which pushes `main`.
   A check there stops for the Repository Admin App: store its credential with `dp-instance secret
   set github-repository-admin-app-credentials`, then run `apply` again, which walks only the
   steps after the move. Once the initial deployment is finished, it keeps this workstation's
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
there. Set your own values in the new checkout's `config/`, which starts as the template's sample
configuration, and commit it to its `main`. Then make the change that
adds the entry, as any other: the apply creates the repository and pushes `main`.

`dp-instance` works only on the components `components.json` lists. A component that is deployed
but missing from the list stops `plan`, `apply` and `prepare --to` until its entry is back.

## Commands

```bash
dp-instance status                           # where the instance stands; changes nothing
dp-instance setup                            # clone the repositories missing here, and map them
dp-instance setup --repository <URL>         # in a new folder: clone the Infrastructure repository first
dp-instance preflight                        # each component's own checks of this workstation
dp-instance preflight --to <version>         # the checks of that Platform Version's templates
dp-instance prepare                          # write your branch's commits into a change here
dp-instance prepare --to <version>           # write an upgrade to the next required stop here
dp-instance prepare --and-open               # write the change, push it and open its pull requests
dp-instance prepare --update-open            # add your commits to the open change
dp-instance plan --local|--open|--main       # plan the local change, the open change or main; changes nothing
dp-instance plan --open --update-pull-requests         # also write the plan into the open change's pull requests
dp-instance plan --step <repo/component/step>          # plan one step alone, as things stand
dp-instance apply                            # plan every step, ask, then apply main as merged on GitHub
dp-instance initial-deployment init|plan|apply         # deploy a new instance's Terraform state account
dp-instance component init <template> --repository <URL>   # get a joining component's template, and list it
dp-instance template-access setup|check      # set up or check this workstation's template access
dp-instance secret list [<name>]             # every secret, or one, and its state
dp-instance secret set <name>                # replace the values you supply of one secret
dp-instance secret reload [<name>]           # restart what reads a secret changed in Key Vault
dp-instance secret rotate <name>             # replace a platform-generated secret
dp-instance unlock <run>                     # clear the run lock a hung command holds
dp-instance self update [--to <version>]     # install the newest dp-instance that runs the platform, or an exact version
dp-instance --version                        # the installed dp-instance version
```

A command's first line names the instance. Its second says what the platform runs, such as
`Platform 2026.9.0, candidate 40`, from what each component applied: two releases while an upgrade
is part applied, or `Platform not applied yet` or `Platform unknown`. Its third says what the command
works on, with the release it goes to when that differs. `preflight` and the commands that work on no
release don't say what the platform runs.

`dp-instance status` says where the instance stands. While another command holds the run lock,
it says that `dp-instance unlock <run>` clears it, for if that command hangs. It lists what is merged
and not applied, then the instance's change, with who opened it, and yours when it is only local.
A change is `local`, `open` once its pull requests open, `merging` while only some have merged,
`merged`, then `applying` while an apply runs it or after one stopped, saying `Running` or how it
stopped. `Left to apply:` names the components an apply that stopped partway left. While any
component is behind `main`, it names the checks the last apply here stopped at and went past:

```text
dm-canary
Platform 2026.9.0
dp-instance 8.0.0

Merged, not applied:
data-platform-infrastructure
- Raise the workloads pool (#921)
- Configuration change (#922)

Change (merging):
Configuration change, by Example-Operator
data-platform-infrastructure
- https://github.com/Example/data-platform-infrastructure/pull/922 (merged)
data-platform-iot
- https://github.com/Example/data-platform-iot/pull/88

Last run:
20261118-234837-prepare
Opened: 2 pull requests to review in GitHub. Merge them together, once every one is approved.

Repositories:
data-platform-infrastructure   1.0.38
- infrastructure
- data-engineering
data-platform-iot   1.0.12
- iot
```

`plan`, `prepare`, `apply` and each pull request's description give the same list: each commit of
`main` since the platform applied that repository, however it was merged. It refuses nothing, so
merges can be batched. `status` and `plan` also say when `main` holds commits the change doesn't;
`dp-instance prepare` rebuilds the local change on the latest `main`, and `dp-instance prepare
--update-open` the open one. `status` names an open pull request
that GitHub holds at another commit than the one pushed.

`dp-instance preflight` runs each component's checks of this workstation: its tools, its sign-in
and its access. It checks `main`'s code, or with `--to <version>` that Platform Version's
templates, before you prepare it. It changes nothing and holds no run lock, so it runs beside any
command, signed out or before the state account exists. `prepare`, `plan` and `apply` run no
preflight; `initial-deployment plan` runs Infrastructure's.

On an instance whose `main` is at a release older than this `dp-instance` runs, it runs only
`status`, `prepare --to` and `preflight --to`, and every other command names the newest published
`dp-instance` that runs that release. Preparing the upgrade, merging it and applying it take the
instance across.

## Make a Change

A change is prepared, planned, reviewed, merged, then applied:

```bash
dp-instance prepare                 # or: dp-instance prepare --to <version>
dp-instance plan --local
dp-instance prepare --and-open
# review in GitHub; merge them together, once every one is approved
dp-instance apply
```

**Prepare.** For a Configuration Change, edit the configuration on a branch of your checkout,
commit it and run `dp-instance prepare`. For an upgrade, run `dp-instance prepare --to <version>`,
the next required stop, once `main` is applied; its release notes say what changed. A fix release
of the Platform Version `main` records needn't wait for the apply.

`prepare` writes the change in its own copy of each repository, on `platform-change` or
`platform-<version>`. It runs no step and pushes nothing. It adds the commits on your branch that
`main` doesn't hold. An upgrade also runs each repository's `upgrade` and each component's
`migrate`, commits what each wrote, and names each file restored over your edit, or removed with
it. Under `Prepared:` it lists each repository's commits it wrote, and counts the files the change adds,
changes and removes there; a moved file is one added and one removed.

```text
Prepared:
data-platform-infrastructure
- 307401233d08 Upgrade to Platform 2026.10.0
- 22 files added, 71 changed, 72 removed
```

At a terminal, a plain `prepare` with no local change first asks what to
prepare, your edits or an upgrade, and for an upgrade which Platform Version. Your checkout is
only an input: edits you haven't committed are left out, or committed to your branch first when
you say so at a terminal. An upgrade starts from what the platform applied, so an upgrade's first
prepare leaves your uncommitted edits out without asking. `prepare --to` asks whether to include
your commits that `main` doesn't hold; a script leaves them out and names them.

The local change is recorded in `.dp-instance/prepared.json`. `prepare` builds it again every time,
from `main` and your checkouts; preparing another change replaces it.

**Plan.** `dp-instance plan` plans every step and changes nothing: `--local` the local change,
`--open` the open change and `--main` `main` as GitHub holds it. With none, a terminal asks which
of those there are, and a script names them and stops. When `main` has commits the change doesn't,
it says so and asks before planning it. It writes its plan to a run of its own
and names the commits of your branch that no prepare has taken. It shows what `apply` shows
before its question, in this order: each step whose plan changes something, with its counts in
Terraform's words and its plan's file; each deferred deploy step; under `Plan Summary:`, the steps
counted by outcome, deploy steps and checks apart; then the checks that didn't pass, those that
block first, each with its count of items and its file; and each step in error. A step is named
with its place in the run first, `[58] data-engineering/snowflake`, which its plan file starts with,
wherever a run names it. A check that didn't pass is `not passed, blocking` or `not passed,
non-blocking`, in the same words and colours wherever it shows.

`dp-instance plan --open --update-pull-requests` also writes the plan into each of the open change's
pull requests' descriptions while each is at the commit planned.

```text
Step Change Details:

[51] data-engineering/data-storage
- 1 output to change
- plans/051-data-engineering-data-storage.txt

Deferred Steps, planned in their turn:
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

**Pull requests.** `dp-instance prepare --and-open` pushes exactly the commits prepared and
opens one pull request per repository, listed under `Pull requests:`. Merge them together, once
every one is approved. Each carries the
same description: an upgrade's versions and release notes, or a Configuration Change's commits; the
change's pull requests; the files restored over an edit; what is merged and not applied; and the
plan of the whole platform, as the screen shows it without its files. It carries the newest plan
made here while a plan would say the same: of exactly the commits pushed, with no `main` moved and
nothing applied since. Otherwise it says it isn't planned. What doesn't fit in a description is cut
from the plan first, then the merged list, the commits and the files restored. It first checks that
the GitHub CLI is signed in on the repositories' host, and names `gh auth login --hostname <host>`
when it isn't.

An instance has one open change. While it is open, `prepare --and-open` keeps your change local,
and `prepare --update-open` adds your commits to the open change; on another operator's change it
asks first, since each of its pull requests then needs approving again. A change whose pull
requests were all closed isn't open. In a Configuration Change, a closed pull
request drops out; an upgrade partly merged waits for its closed pull requests to be reopened and
merged.

## Apply

Merge the change's pull requests together in GitHub, then run `dp-instance apply`. It works from
`origin/main` in its own copy. It refuses a change only part of which `main` holds, and applies
`main` beside a change not merged yet, listing it under `Change (open), not in this apply:`.

1. It plans every step, as `plan` does, and saves each deploy step's plan under
   `.dp-instance/runs/<run>/plans/`. A step behind a step with changes is deferred, planned in its
   turn; one behind a blocking check that didn't pass is blocked; one behind a step in error is
   held. An error there applies nothing, and so does a blocked step: the apply lists each blocking
   check that didn't pass, with its count of items and its file, and ends.
2. It shows the plan as `plan` does, then asks once about the steps listed, each counted once.
   Above the question, `These destroy or revoke:` lists each thing a change destroys, replaces or
   revokes under its step, or `can't say which` for a step that doesn't name them. Each step's
   plan file names every address it changes. `y` applies, `n` applies nothing.

   ```text
   Step Change Details:

   [51] data-engineering/data-storage
   - 1 output to change
   - plans/051-data-engineering-data-storage.txt

   Deferred Steps, planned in their turn:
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
   [12] infrastructure/network   applied   12.7s
   - 1 to add

   [13] infrastructure/dns-check   passed   2.4s
   - 4 of 4 items passed
   - handoffs/infrastructure/dns-check.md
   ```

Approval is the call of the person accountable for the instance. Stop and ask about any destroy
(`-`) or replace (`-/+`) of data, or a change the release notes don't explain.

`apply --auto-approve` asks nothing for a change that destroys nothing. A destroy or replacement,
or a change that doesn't say whether it destroys, still needs a person at a terminal. Without one,
such a change ends the apply, naming it: before anything applies, or, when a step planned again in its turn has it, at
that step, after the steps before it have applied.

While the steps apply:

- A deferred step, or one a step it depends on deferred, is planned in its turn. A change that
  destroys nothing applies, covered by the opening `y` as by `--auto-approve`. One that destroys
  or replaces asks again, `<step> destroys or revokes something, so it asks again.`, showing that
  step and what it destroys in the same shape. With no change it passes. A
  step still deferred holds back the steps that depend on it.
- A step whose plan changed since it was saved, as a plan that reads the time does, ends the apply
  in error. Run `dp-instance apply` again: it plans the step again and asks.
- A check runs in its turn when a step it depends on changed something, the live line saying
  `Checking <check>`. At a terminal, without `--auto-approve`, a check that blocks and doesn't pass
  shows only that check and offers `r retry    q stop`: `r` runs that check again once the work is
  done, the answers' line becoming `retrying...`, and the apply goes on if it passes. Otherwise the
  apply ends there, nothing after it applied, listing the check under `Stopped at a blocking
  check:`. A check that is its component's last step, as `adoption-release-check` is, holds no step
  back: the components after it apply, `r` is offered once they have, and the apply ends with exit
  code 2, naming the check, while it doesn't pass. A check that doesn't block holds nothing back; the
  apply ends listing it under `Remaining items from non-blocking check failures:`.
- A step whose apply fails ends the apply there.

Each component's applied commit is recorded once its last step is done. An apply that finishes
the open change clears it; your local change stays until `main` holds it. One that stops leaves
nothing behind but the platform and how it stopped: run `dp-instance apply` again.

Never stop a run while a step applies. Ctrl-C reaches the component, which ends once Terraform
finishes what it started; a second Ctrl-C stops it at once. A run that stops can leave work held:
run `dp-instance apply` again promptly.

When an apply opens the Managed Repository's Adoption PR, its Production Data Engineers merge it,
which deploys Integration, and release it, which deploys Production. The upgrade is complete when
`dp-instance plan --main` ends with no changes. The next upgrade can be prepared only once the Adoption PR
is released. One that can't pass its checks can be closed: the next apply opens it again.

## Several Operators

The instance has one open change, which `status` shows from every workspace with who opened it.
While it is open, prepare yours locally and open it once that change is applied, or add to it with
`prepare --update-open`. Apply from the workspace that merged, right after merging. Run
`dp-instance self update` to stay on the `dp-instance` that runs the platform.

## Secrets

The secret commands run each component's own, from `main` as merged on GitHub in `dp-instance`'s
copy, so a secret that the release being applied adds is found. A rotation, with the readers it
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
approves, and never about another command's run lock: giving the values is the intent to set them. Without a terminal, a field not given ends the command, naming
it. The check's file names the environment variables that can supply a secret instead.

## How a Command Ends

A command ends one of three ways, as Terraform does:

- **No changes:** exit code 0.
- **Changes:** exit code 2, when something is left, such as a decision to approve, values only a
  person supplies, or outside work the run waits on.
- **Error:** exit code 1, wrong usage and a sign-in to renew included.

A command that wrote a change, such as `prepare`, or planned one ends 2, so a shell's `&&` stops
after it. So does `prepare --and-open` while a pull request is left to merge.

A command ends with a sentence saying how it ended, then, when it keeps one, its run record and the
command's time:

```text
Applied.

Run record: .dp-instance/runs/20261118-234837-apply/
Time: 12m 4s
```

A plan names only an error there, since its report says the rest. The run's `run.json` keeps the
result; an apply's also lists the steps it applied, the check it stopped at and those it went past.

An error is said once, in the ending, with any command only you can run, such as a sign-in to
renew. A step that fails names the run's `log.txt`, where the tool's own error is. A check that
didn't pass is listed with its count of items and its file. Under **Waiting on:**, the
ending lists the operator's own work, such as an Adoption PR left to merge or release.

Each check that ran writes its file, `.dp-instance/runs/<run>/handoffs/<component>/<check>.md`:
its name, when it ran and its counts; what every item shares, once; then the items not passed and
those passed. Each item says what it is, what was found, who does it (a prerequisite, a handoff,
or the platform's own work) and the exact values it needs. The screen names a file of the run by
its path in the run's folder, `handoffs/<component>/<check>.md` or `plans/<step>.txt`. An item waived is one nothing checks yet. Pass the file to whoever
holds the rights; how to do the work is that system's own process.

## The Run Lock

`prepare`, `plan`, `apply`, `component init` and the `secret` commands hold the instance's run
lock while they run. They refuse while another command holds it, naming who and since when, and
before the state account exists, naming `dp-instance initial-deployment apply`. With no
`platform-runs` container in the account, they and `unlock` refuse, naming the container and the
account and giving the `az storage container create` command that creates it. `status` holds the
lock only while it reads; the other commands hold none. A command that crashes releases the lock
within a minute. `dp-instance unlock <run>` clears it, only for a command that hangs while its
process is alive.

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

Bring each change and its plan file to the accountable person, and use `--auto-approve` only when
the accountable person says so. Nothing else approves a change: no ID and no environment variable.
The components `dp-instance` runs never prompt.

A script reads the exit code for how a command ended, and the result's `status` for which stop it
is:

| Exit code | Result `status` | What the result carries |
| --- | --- | --- |
| 0 | `no-changes` | `message` |
| 1 | `error` | `message` and, for a run's error or wrong usage, `reason` (`usage` for wrong usage) |
| 2 | `changes` | `left`: each thing left, with its `entry`, its `kind` (`change`, `deferred`, `check` or `question`) and its `summary` |
