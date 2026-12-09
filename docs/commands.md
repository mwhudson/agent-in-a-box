# Command reference

Run `aiab run`, `aiab remove`, etc. from inside the project directory you want
the agent to work in (or use `--for DIR` on the commands that accept it).

- [aiab run](#aiab-run)
- [aiab shell](#aiab-shell)
- [aiab stop](#aiab-stop)
- [aiab remove](#aiab-remove)
- [aiab mv](#aiab-mv)
- [aiab forget](#aiab-forget)
- [aiab mount / aiab unmount](#aiab-mount--aiab-unmount)
- [aiab net](#aiab-net)
- [aiab base](#aiab-base)
- [aiab limits](#aiab-limits)
- [aiab env](#aiab-env)
- [aiab profile](#aiab-profile)
- [aiab opencode](#aiab-opencode)
- [aiab monitor](#aiab-monitor)
- [aiab upgrade](#aiab-upgrade)
- [aiab list](#aiab-list)
- [aiab transcript-grep](#aiab-transcript-grep)
- [aiab gc](#aiab-gc)
- [aiab lxc](#aiab-lxc)

## aiab run

```
aiab run <agent> [--for DIR] [--add-mount DIR]... [--add-mount-rw DIR]... [--base RELEASE] [--profile NAME] [--no-git-guard] [--shell] [--no-tmux] [--workshop NAME] [-- AGENT_ARGS...]
```

- `<agent>` — `claude`, `opencode`, `copilot`, or `rhema` (experimental:
  [Rhema Code](https://rhema.rs); it has no default provider, so in restricted
  network mode `aiab net allow` the API domain of the one you log in to).
- `--for DIR` — run the agent for `DIR` instead of the current directory; `DIR`
  is the container's working directory, mounted at `/work/<basename>`.
- `--add-mount DIR` — mount `DIR` **read-only** into the container and record it for this directory (repeatable).
- `--add-mount-rw DIR` — mount `DIR` read-write and record it (repeatable).
- `--base RELEASE` — build/use Ubuntu `RELEASE` (e.g. `22.04` or `jammy`) and
  record it for this directory.
- `--profile NAME` — apply a named profile for this run (see
  [`aiab profile`](#aiab-profile)).
- `--no-git-guard` — don't shadow the repo's `.git/hooks` and `.git/config`
  (see [the git guard](concepts.md#protecting-the-host-repo-the-git-guard)).
- `--shell` — open an interactive shell in the container instead of the
  agent. To reach a shell *alongside* a running agent rather than instead
  of one, use [`aiab shell`](#aiab-shell), which puts it in a tmux window
  you can switch to.
- `--no-tmux` — don't wrap the session in tmux with an `aiab monitor` control
  pane (see [Launching it](#launching-it) under `aiab monitor`).
- `--workshop NAME` — run the agent in the project's [Canonical
  Workshop](https://github.com/canonical/workshop) workshop `NAME` instead
  of an aiab container (experimental; see [below](#running-in-a-workshop)).
- Anything after `--` is passed straight through to the agent.

`--add-mount` / `--add-mount-rw` mounts are remembered for the directory (see [`aiab
mount`](#aiab-mount--aiab-unmount) below), so they're re-applied on later runs
and for other agents in the same directory. Mounts recorded for the directory
are re-applied on every run regardless.

The base container is created automatically on first use. Authenticate inside
the container on first run; credentials are stored under
`~/.local/share/aiab/<agent>/home` and reused afterwards.

You can run several agents for one directory at once — they share the session
container, its network policy and its filtering proxy, and the container stays
up until the last one exits. They also share the *one working tree*, so keeping
concurrent agents out of each other's way is the agents' own business: most can
put a session in its own git worktree, and aiab leaves that to them.

To run Claude against [OpenRouter](https://openrouter.ai) instead of the Claude
API, use the built-in `openrouter` profile:

```
aiab run --profile openrouter claude
```

On first use it prompts for your OpenRouter API key and writes it to
`~/.local/share/aiab/claude@openrouter/home/.claude/settings.json`. See
[`aiab profile`](#aiab-profile).

### Running in a workshop

`aiab run --workshop NAME AGENT` runs the agent in workshop `NAME` of the
Workshop project containing the directory. aiab is a frontend here: the
workshop and its definition are yours, created and changed the Workshop way
(`workshop init`, editing `.workshop/NAME.yaml`, `workshop refresh`), and
every `workshop` command works on it as usual. It:

- creates the workshop if the directory isn't in a Workshop project yet, or
  is one aiab created: it writes a starter definition (the agent's SDK, the
  directory's [`aiab base`](#aiab-base), and the git guard's hooks plug) to
  the directory's aiab state dir, not the directory, and launches it with
  `workshop launch --definitions`. Mounts recorded for the directory (see
  [`aiab mount`](#aiab-mount--aiab-unmount)) go in too. The path is printed;
  from then on the definition is yours to edit. To keep the definition in
  the repo instead, run `workshop init` yourself first;
- launches or starts the workshop if it isn't running;
- checks the definition has the agent's SDK (`claude` → `claude-code`,
  `copilot` → `copilot`; other agents aren't supported yet), and if not,
  says what to add;
- gets the agent its login from your host keyring, through Workshop's
  [secret interface](https://ubuntu.com/workshop/docs/explanation/interfaces/secret-interface/),
  rather than aiab's shared logins. The starter definition has a `secret`
  slot on the `system` SDK, `claude-oauth`, that looks up the keyring item
  with `service: claude-code` (the one the claude-code SDK's README has you
  store), and when aiab creates the workshop it connects the SDK's
  `oauth-token` plug to it. The SDK's `claude` wrapper then runs Claude
  with that token. On later runs aiab only checks, and says what's missing:
  the slot, the connection (aiab doesn't reconnect a plug you disconnected),
  or the keyring item, with the commands to add it:

  ```
  workshop exec NAME -- claude setup-token
  secret-tool store --label='claude-code login' --collection=default service claude-code
  ```

  `secret-tool` (in `libsecret-tools`) asks for the token, so it isn't on a
  command line. Without a keyring login Claude asks you to log in, and keeps
  that in the workshop's own `claude-config` plug, per workshop. Workshop's
  docs are clear that a connected secret can be read by anything in the
  workshop, the agent included: it keeps the token out of files and
  definitions, not away from the agent;
- for the git guard, points a mount plug over `/project/.git/hooks` at its
  copy of the hooks, and asks you to add the plug if the definition lacks
  it (`--no-git-guard` skips this). A mount plug can only cover a directory,
  so `.git/config` isn't guarded;
- points the mount plugs of the directory's recorded mounts at their host
  directories, and notes any recorded mount the definition doesn't have;
- runs the agent with `workshop exec`, in the matching directory under
  `/project`, with the directory's [`aiab env`](#aiab-env) variables. As
  with aiab's own containers, the session runs under tmux with an `aiab
  monitor` pane below it (unless `--no-tmux`).

aiab remembers which workshops it has run agents in for the directory, and
[`aiab mount` / `aiab unmount`](#aiab-mount--aiab-unmount) and the
monitor's Mounts tab change those workshops too. Adding a mount adds a
mount plug to the workshop's definition, on the agent's SDK entry (Workshop
only allows mount plugs on regular SDKs), and applies it to the running
workshop with `workshop refresh --in-place`, without rebuilding it. The
edit keeps the file's comments and layout, and marks the plug with a
comment. If the definition has other changes that would need a rebuild, the
in-place refresh fails, the definition is put back, and aiab says so.
Removing a mount, or changing whether it's read-only, does need a rebuild,
so aiab only edits the definition and tells you to run `workshop refresh`
when you're ready to lose what's been done in the workshop since its last
launch or refresh. Editing definitions needs
[ruamel.yaml](https://pypi.org/project/ruamel.yaml/)
(`apt install python3-ruamel.yaml`).

The monitor's [Workshop tab](#workshop-tab) shows the workshop's SDKs and
plugs, connects and disconnects plugs, adds and removes SDKs, and applies
the definition.

Each Workshop command aiab runs to change something is printed first, so
you can see what it did and do it yourself.

Three of the Workshop features this uses aren't upstream yet: definitions
kept outside the project (`--definitions`), pointing a plug at an existing
directory while the workshop runs (`workshop remount --adopt`), and
applying definition changes without a rebuild (`workshop refresh
--in-place`). Set `AIAB_WORKSHOP` to a `workshop` binary built from the
`aiab-features` branch, and to use a `workshopd` built from it alongside
the installed one, set `WORKSHOP_SOCKET` to its socket. aiab passes
`AIAB_WORKSHOP` and the `WORKSHOP_*` variables on to the tmux session and
the monitor pane, which tmux would otherwise start with its server's
environment.

`--add-mount`, `--base` and `--profile` don't apply: mounts, the base and
the SDKs belong in the definition (use `aiab mount` for mounts). Not carried
over from aiab's own containers: the network allowlist, the monitor's Shell
button (use `workshop shell`), clipboard, and the delayed stop.

## aiab shell

```
aiab shell [AGENT] [--for DIR] [--profile NAME] [--pane]
```

Opens — or switches to — a shell inside the directory's session container.

Inside tmux it is a window of its own next to the agent's: the first ask opens
it, every later ask switches back to the one already there. So `C-b l` (tmux's
last-window) toggles between the agent and a shell in the box it is working
in, and `C-b w` lists both. From a bare terminal it hands *that* terminal to
the window instead, joining the directory's session group if agents are
already running for it (see [Launching it](#launching-it)). With no tmux
installed at all there is no window to switch to, so it simply becomes the
shell.

`AGENT` can be left out when you ask from inside an agent's own aiab window:
that session is named after the container, so it already says which agent (or
isolated profile) you are sitting in. Anywhere else — a tmux session of your
own, a bare terminal, a different directory — say which: `aiab shell claude`.

The shell is a full session rather than a bare `lxc exec`: the same mounts,
environment, network policy and git guard as the agent gets, and it holds the
per-container lock, so the idle-stopper won't take the container down while
you are standing in it. It is exactly what [`aiab run --shell`](#aiab-run)
opens — `aiab shell` is that plus the window, and finding the window again
next time.

The shell gets **no monitor pane** of its own. Two monitors are not in
themselves a problem — they hold the "a monitor is attached" marker shared,
precisely so concurrent `aiab run`s each get one — but notifications are
deduplicated per process, so every parked host would raise two desktop
banners. While you are in the shell, network decisions belong to the agent
window's monitor (its [Shell button](#the-shell-button) is the same shell from
the other side) or to [`aiab net`](#aiab-net). With no monitor running
anywhere for the directory, the proxy stays fail-fast as usual.

When the shell exits its window closes, and tmux shows you whatever is next —
the agent, if that is all there is. The window belongs to the agent's tmux
session, so it also goes away if the *agent* exits first: ending a run returns
that terminal by killing its session, and a shell window in it is killed too.

### Keeping the monitor in view

A window is a window: while you are in the shell you cannot see the monitor,
which is a split of the agent's window — and tmux cannot show one pane in two
windows. (A popup cannot stand in for it either: tmux does not update panes
while a popup is up, so the monitor behind it would be a frozen snapshot.) The
window still signals: a parked host rings the bell, which tmux shows as an
alert flag on the agent's window in the status line, and the desktop
notification carries the Allow / 15m / Deny buttons regardless.

When you would rather see it, `aiab shell --pane` puts the shell in the window
you are in instead — ten lines between the agent and its monitor, so all three
are live at once:

```
┌────────────────┐        ┌────────────────┐
│ agent          │        │ agent          │
│                │        ├────────────────┤
│                │   →    │ shell     (10) │
├────────────────┤        ├────────────────┤
│ monitor   (10) │        │ monitor   (10) │
└────────────────┘        └────────────────┘
```

Asking again with `--pane` puts it back in a window of its own, and plain
`aiab shell` while it is here takes it back out and switches to it. It is one
shell throughout: a tmux pane keeps its process when it is moved between
windows, so whatever is running in it survives the trip. That is also what
"parked in its own window" means — a window's panes keep running while you
look elsewhere, which is as close as tmux comes to a pane that is hidden by
default; there is no hidden pane *within* a window.

The agent pays for the space while the shell is there, so on a short terminal
expect it to be tight — `C-b z` zooms the shell to the full window and back.

### Binding it to a key

aiab does not bind a key for this, deliberately. tmux key tables are
server-wide — there is no per-session scope for a binding — so a key aiab
claimed would change your own sessions too. (The `mouse` option it sets is
per-session; `focus-events` is server-wide only because tmux gives it no
narrower scope, and that is called out under
[Waiting agents](#waiting-agents).) The verb is aiab's; the keymap stays
yours:

```tmux
bind-key S run-shell -c '#{pane_current_path}' 'aiab shell'
```

`run-shell` runs the command on the tmux **server**, so `aiab` has to be on
the server's `PATH`, and `-c` is what makes the shell be for the directory of
the pane you pressed the key in rather than wherever that server was started
from. No agent name is needed in an aiab window, per the inference above.

## aiab stop

```
aiab stop <agent> [--for DIR] [--profile NAME] [--force]
```

Stops the session container for the directory (current directory, or `--for
DIR`) **without deleting it**: everything inside it survives, so the next
`aiab run` starts it again rather than rebuilding it from the template.

A container already stops itself a few minutes after its last session exits,
so this is for stopping one *now* — to free its memory, or before
[`aiab mv`](#aiab-mv). An isolated profile runs in its own container, so pass
`--profile NAME` to stop that one.

It refuses while the container is in use, which means either of:

- another `aiab run` is still in a session there (it holds a lock on the
  container for the duration of the session);
- the agent has a session running in the **background** — Claude Code's
  `/background` keeps a conversation alive after the foreground process exits,
  and stopping the container would kill it. This is the same case the
  idle-stopper refuses to reap.

`--force` stops it anyway. Use [`aiab remove`](#aiab-remove) to delete the
container instead of stopping it.

## aiab remove

```
aiab remove <agent> [--for DIR] [--profile NAME]
```

Deletes the session container for the directory (current directory, or `--for
DIR`). The base/template container is left intact, so the next run clones a
fresh one quickly. An isolated profile runs in its own container, so pass
`--profile NAME` to remove that one.

## aiab mv

```
aiab mv [--after] OLD NEW
```

Moves a project directory and takes its aiab records with it. Everything aiab
records for a directory is keyed by the directory's **path** — mounts, network
policy, base release, limits, environment, and the state dir holding the saved
setup script and each agent's session history — so moving the directory with
plain `mv` orphans all of it. Worse, the records then look like a deleted
directory's, and [`aiab gc`](#aiab-gc) reclaims them, state dir included.

`aiab mv` re-keys the lot instead:

- the five per-directory JSON records (`mounts.json`, `network.json`,
  `base.json`, `limits.json`, `env.json`);
- the state dir (`dirstate/<basename>-<hash>/`), renamed to the new path's
  slug with its contents — setup script, each agent's home for this directory
  — and its `.source` marker updated;
- mounts recorded **by other project directories** that point at the moved
  directory, or into it. A sibling tree you `aiab mount`ed elsewhere keeps
  working.

The moved directory's session containers are **removed**, because both their
name and their mounts derive from the old path. Nothing durable lives in them:
the next `aiab run` clones a fresh one from the template, replays the recorded
mounts, and `/setup-container` restores the dev environment from the saved
script. Stop or exit any session there first — `aiab mv` refuses while a
container is in use, on the same two conditions as
[`aiab stop`](#aiab-stop).

Which of the two things it does is inferred from what's on disk, because
repairing records *after* a move you already made is the likelier way to reach
this command:

| `OLD` | `NEW` | what happens |
| --- | --- | --- |
| exists | doesn't | the directory is moved, then the records follow |
| gone | exists | records only — the move already happened |
| neither | | error: nothing to go on |
| exists | exists | ambiguous: pass `--after` to mean records-only |

`--after` always means records-only and never touches the filesystem. (It's
spelled after `hg mv --after`; `git mv` has no such flag.) Neither directory
has to exist for the repair, so a move made months ago is still fixable. If
you no longer remember the old path, it is still recorded: `aiab list` shows
it as a container's source dir, and each state dir's `.source` file names the
directory it belongs to. Don't reach for `aiab gc` to find it — that's the
command that *deletes* the orphans.

If `NEW` already has aiab records of its own — you ran an agent there after
moving it, say — `aiab mv` refuses rather than merge two directories' mounts,
policies and session histories. [`aiab forget`](#aiab-forget) clears the ones
at `NEW` if they're not worth keeping.

> **The agent's own history is keyed separately.** Each agent keys its
> per-project state (Claude Code's `~/.claude/projects/<path>/`, Copilot's
> `trustedFolders` and tool approvals) by the path *inside* the container,
> which is `/work/<basename>`. So moving a directory to a new parent keeps the
> basename and leaves all of that intact, while **renaming** it starts the
> agent's own history fresh. The old transcripts aren't lost — they're still
> in the state dir that `aiab mv` just moved, under the old key — but the
> agent won't offer them for `--continue`.

## aiab forget

```
aiab forget [--for DIR] [--yes]
```

Deletes everything aiab records for the directory (current directory, or
`--for DIR`): its session containers, its mount/network/base/limits/env
records, and its [state
dir](concepts.md#per-directory-state-and-the-setup-script-aiab) — the saved
setup script and each agent's session history for this directory.

This is what [`aiab gc`](#aiab-gc) does for a directory that no longer exists,
for one that is still here. Use it to clear the way for
[`aiab mv`](#aiab-mv), or to drop a project you're done with without waiting
to delete the directory itself.

The directory is **not** touched, and neither is anything shared between
directories: the agents' credentials (`~/.local/share/aiab/<agent>/home`), the
global network policy, your profiles, and the base/template containers all
stay. Mounts that *other* project directories recorded pointing into this one
are left alone too — they're those directories' records, and the directory
they name still exists.

Because it destroys session history for a directory you may still be working
in, it lists what will go and asks first. `--yes` (`-y`) skips the prompt. It
refuses while a container is in use, on the same two conditions as
[`aiab stop`](#aiab-stop).

## aiab mount / aiab unmount

```
aiab mount   [--for DIR] [--ro | --rw] [--workshop NAME] DIR [DIR ...]
aiab unmount [--for DIR] [--workshop NAME] DIR [DIR ...]
```

`mount` records each `DIR` as an **extra mount for the project directory** and
adds it to every agent container (`claude`, `opencode`, `copilot`, `rhema`) that
already exists for it. Because the set is recorded (in
`~/.local/share/aiab/mounts.json`, keyed by the directory), it also reaches
containers that don't exist yet: a different agent started for the same
directory, or a container deleted and recreated, gets the same mounts
automatically — `aiab run` replays them every time it brings a container up.
Run-time `--add-mount` / `--add-mount-rw` mounts are recorded the same way.

Running containers pick the mounts up immediately; stopped ones apply them the
next time they start. It's fine to `mount` before any container exists — the
mounts are just recorded for later.

Mounts are **read-only by default** — handy for reference code you want the
agent to read but not change. Re-running on an already-recorded directory just
reconciles its mode, so `aiab mount --rw DIR` flips an existing read-only mount
to read-write (and `--ro DIR` flips it back).

`unmount` drops each `DIR` from the directory's record and removes it from any
existing containers, so it isn't replayed on the next run.

- By default both target the current directory; use `--for DIR` to target a
  different project directory.
- `--ro` / `--rw` — read-only (the default) or read-write (`mount` only).
- Both also change the Workshop workshops that `aiab run --workshop` has
  used for the directory, plus `--workshop NAME` if given: see
  [Running in a workshop](#running-in-a-workshop). In a workshop the mount
  is at `/work/<basename>` too.

## aiab net

```
aiab net status   [--for DIR]
aiab net restrict [--for DIR]
aiab net open     [--for DIR]
aiab net allow    [--for DIR | --global] [--agent AGENT] [--duration TIME] DOMAIN...
aiab net deny     [--for DIR | --global] [--agent AGENT] DOMAIN...
```

The interactive console for steering the proxy live is a separate command,
[`aiab monitor`](#aiab-monitor).

By default a directory's network policy is **restricted**; `aiab net open`
records an **open** (unrestricted) policy for directories where you want the
old free-for-all back, and `aiab net restrict` switches one back again. The
policy is persisted per project directory (like `aiab mount`'s record, so it
applies to every agent and survives container recreation). When an agent
starts in a restricted directory:

- the container's NIC (inherited from the default profile) is masked, so it
  has **no direct network access at all**;
- a small filtering HTTP(S) proxy is started on the host and exposed inside
  the container (at `127.0.0.1:3128`, via an LXD proxy device), and the agent
  is launched with `HTTP_PROXY`/`HTTPS_PROXY` pointing at it. The proxy
  listens on an *abstract* unix socket — snap-confined LXD can't dial
  filesystem socket paths under your home directory — with a peer-credential
  check (root and your uid only) standing in for socket file permissions;
- the proxy only admits requests to the agent's own API domains (Claude needs
  `anthropic.com`/`claude.ai`, copilot needs `github.com`/`githubcopilot.com`,
  and so on — see `aiab net status` for the full per-agent list) plus the
  directory's recorded allowlist, and refuses its denylist. Everything else
  gets a 403 naming the host, and is logged to
  `~/.local/share/aiab/proxy/<container>.log`;
- every byte of an admitted request passes through the proxy too, so it also
  counts them, per host, into
  `~/.local/share/aiab/proxy/<container>.bytes` — which is what
  [`aiab monitor`](#aiab-monitor) shows as
  [traffic figures](#traffic-figures). Both files go away with the session.

`allow` adds domains to the allowlist, `deny` to the denylist (subdomains
included in both: allowing `github.com` also allows `api.github.com`). The
two are kept disjoint — allowing a domain drops its deny record and vice
versa — and when rules overlap, the most specific one wins, so you can allow
`api.x.com` inside a denied `x.com`. The proxy re-reads the policy on
**every request**, so changes take effect immediately in running sessions —
when the agent hits a wall mid-task, run `aiab net allow some.domain` from
another terminal and it can carry on. `--duration 10m` (also `90s`, `2h`,
`1d`; bare numbers are minutes) makes a grant that lapses on its own;
re-allowing a domain replaces its expiry.

`--global` records the rule on a single allow/deny list shared by **every**
directory, instead of the current one — handy for the domains you find
yourself allowing in project after project. A directory's own rules take
precedence over the global ones (on an equal-length match the local rule
wins; a longer global rule still beats a shorter local one), and `aiab net
status` prints the global list under its own heading. `--global` can't be
combined with `--for`.

`--agent AGENT` scopes a rule to one agent — handy when only one agent needs a
domain, e.g. an MCP server you've installed for `opencode`:

```
aiab net allow --global --agent opencode mcp.example.com
```

The agent axis is orthogonal to the directory axis, so they combine freely:
`--agent` on its own scopes to the current directory for that agent, add
`--global` to cover every directory, or `--for DIR` for another one. An agent
sees the all-agents rules plus its own; other agents never see agent-scoped
rules. The built-in defaults are themselves the all-agents/per-agent layer of
this system: the apt baseline applies to every agent, and each agent's own
API/auth/telemetry domains (shown by `aiab net status`) are its per-agent
defaults — they are always allowed and can't be denied.

Mode changes (`restrict`/`open`) only take *full* effect the next time an
agent starts, because the NIC masking and proxy environment are applied at
launch. `aiab net open` does loosen a running restricted session immediately
(the proxy starts passing everything), but direct, un-proxied network access
only returns on the next run.

Caveats:

- Only **proxy-aware** traffic works in restricted mode. HTTPS/HTTP clients
  that honour the proxy environment (the agents themselves, curl, git's
  https transport, pip, npm, apt) are fine; ssh (so git-over-ssh) and
  raw-socket protocols are simply cut off.
- Hostname filtering is policy, not adversarial containment: anything the
  agent can reach over an allowed CONNECT, it can tunnel arbitrary data
  through. The threat model is "keep the agent from wandering", same as the
  filesystem sandbox.
- Template provisioning and `aiab upgrade --template` are unaffected — they
  need apt and the agent installers, and don't run agent-authored code.
  Upgrading a directory's own container (`aiab upgrade`) does go through the
  directory's rules, plus the domains the agent's installer needs; see
  [aiab upgrade](#aiab-upgrade).

## aiab base

```
aiab base [--for DIR]                 # show the directory's base release
aiab base [--for DIR] RELEASE         # set it (e.g. 22.04, jammy or devel)
aiab base [--for DIR] default         # clear back to the default (26.04)
```

By default a directory's containers are built on Ubuntu 26.04. `aiab base
RELEASE` overrides that for one project directory; `RELEASE` is a version
(`22.04`), a codename (`jammy`), or `devel` for the release currently in
development, and `default` clears the override. Like `aiab net` and `aiab
mount`, the choice is persisted per directory (keyed by the resolved path) and
only edits recorded state — no LXD connection needed.

Codenames and `devel` are resolved from the host's `distro-info-data`
(`/usr/share/distro-info/ubuntu.csv`), which every Ubuntu and Debian system
has, so new releases work without an aiab update; a small built-in table
covers hosts that lack it. With no argument the command lists the releases
still in standard support (plus the devel one) from that same data — a
suggestion, not a limit: any release with an `ubuntu-daily:` image can be
used, including ones past EOL. `devel` is resolved when you set it, so what's
recorded is a fixed version (`aiab base devel` today records `26.10`) rather
than an alias that would quietly mean the next release in six months.

Templates are built from the `ubuntu-daily:` remote, whose images are rebuilt
continuously — so a new template has fewer updates to install, and the
in-development release works as a base before it is published to the release
(`ubuntu:`) remote.

Each agent gets its own template **per release**. The default release keeps the
plain template name (`claude`); other releases get a separate template
(`claude-base-2204`), built lazily the first time you run an agent for a
directory set to that release. `aiab upgrade --template` refreshes every
template that exists, whatever its release.

Changing a directory's base takes effect on the next `aiab run` there: if the
directory already has a session container built from a different release, it is
discarded and re-cloned from the right template. Your work isn't in the
container — the working directory is a host bind mount — so the rebuild is just
the clone cost.

Every container records the release it was built on (`user.aiab_base`), which
is what that check compares against — not the name, since the default
template's bare name means "the default" and so stops meaning what it did
whenever the default moves. A template whose record disagrees with the release
now being asked for is deleted and rebuilt, and any session cloned from it goes
with it. Containers created before the record existed are dated from their
name: an alternate-base one says its release outright, and a bare-named one
must be from 24.04, the default before 26.04. So the first `aiab run` after
upgrading to a 26.04-default aiab rebuilds each agent's default template —
once, and only for the agents you actually use.

## aiab limits

```
aiab limits [--for DIR]                            # show the directory's limits
aiab limits [--for DIR] [--cpu N] [--memory SIZE]  # set one or both
aiab limits [--for DIR] --reset                    # restore the defaults
```

Shows or sets the CPU and memory limits applied to a directory's session
containers. The defaults are **4 vCPUs** and **8GiB**. `--cpu N` and
`--memory SIZE` (e.g. `8GiB`, `512MiB`) update the limits individually;
`--reset` restores both. Like the other state commands the choice is persisted
per directory and only edits recorded state — no LXD connection needed.

Limits are (re-)applied on every `aiab run`, and LXD applies CPU/memory changes
to a running container immediately, so adjusting them takes effect on the next
run (and a running session picks the new values up the next time it starts).

## aiab env

```
aiab env list  [--for DIR]
aiab env set   [--for DIR] [--agent AGENT] NAME VALUE
aiab env unset [--for DIR] [--agent AGENT] NAME
```

Records environment variables to inject into the agent process when it runs in
a directory. By default a variable applies to **every agent** run there;
`--agent AGENT` scopes it to a single agent, and an agent-specific value
overrides the directory-wide one. Like `aiab mount`/`aiab net`, the records are
persisted per directory (in `~/.local/share/aiab/env.json`) and only edit
recorded state. They take effect the next time an agent starts.

`HOME`, `PATH`, and the user-session, network-proxy and clipboard variables are
managed by aiab and stay authoritative — `set` refuses `HOME`/`PATH`, and the
rest can't be overridden by a recorded value.

This is the building block for per-directory credentials. Agents that read their
key straight from the environment can be pointed at a directory-specific key
this way — for example, a different OpenRouter key for `claude` in one
directory:

```
aiab env set --agent claude ANTHROPIC_AUTH_TOKEN sk-or-...
```

opencode is the exception: its stored login (`opencode auth login`) takes
precedence over an environment variable, so a per-directory opencode key goes
through [`aiab opencode config`](#aiab-opencode) instead, which writes a config
file (config outranks the login) and injects the pointer to it via this
mechanism.

## aiab profile

```
aiab profile list
aiab profile show NAME
aiab profile add NAME [--agent AGENT]... [--isolated] [--env NAME=VALUE]... [--allow DOMAIN]... [--description TEXT]
aiab profile remove NAME
```

A **profile** is a named agent execution variant applied with `aiab run
--profile NAME`. It coordinates a small set of runtime concerns that otherwise
need to change together: agent environment, network domains, and optionally the
agent's credential and session identity. It is not a general-purpose manager
for the agent's prompts, config files, mounts, or resource limits.
Those remain the responsibility of the agent or of the corresponding aiab
command.

Unlike everything under [`aiab env`](#aiab-env) or [`aiab
net`](#aiab-net), a profile isn't recorded against a project directory — it is
chosen per run, so the same directory can be used with and without one.

A profile carries:

- `--env NAME=VALUE` — environment variables injected into the agent. A
  variable recorded for the *directory* wins over the profile's, so precedence
  is dir > profile. The `--env` option accepts the environment variables that
  the upstream agent uses for provider, model, or other runtime selection; it
  is not intended to model the agent's complete configuration surface.
- `--allow DOMAIN` — domains always reachable while the directory is in
  restricted mode. These join the agent's own API domains rather than the
  recorded allow list, so a profile that points an agent at a different
  endpoint works without a separate `aiab net allow`.
- `--agent AGENT` — restrict the profile to one or more agents (repeatable).
  Running it against an agent it doesn't list is an error, not a silent no-op.
  Omit it and the profile applies to any agent.
- `--isolated` — give the profile its own **credential store** and **session
  container**, instead of sharing the agent's.

### When to use --isolated

`--isolated` is the difference between a profile that changes an agent's
*settings* and one that forks its *identity*.

Use it when the profile changes who the agent authenticates as — the built-in
`openrouter` profile sets it, so an OpenRouter token never lands in the same
`~/.claude` as a Claude login. Credentials live in
`~/.local/share/aiab/<agent>@<profile>/home`, and sessions run in a container
named `<agent>-<profile>-<dir>`.

Leave it off when the profile only layers settings — a profile that tightens
the network, say. It then reuses the agent's normal credential store and
container, so entering it doesn't mean authenticating again.

Either way the **template container is shared**: a profile changes how an agent
is executed, never how it's *installed*, so there's nothing to build twice.
Agent configuration that is not represented by the profile remains in the
agent's own config files or in commands such as `aiab env` and `aiab opencode
config`.

### The built-in openrouter profile

`openrouter` ships with aiab and points Claude Code at
[OpenRouter](https://openrouter.ai):

```
aiab run --profile openrouter claude
```

It is scoped to `claude`, isolated, allows `openrouter.ai`, and sets the
endpoint plus a `/model` picker entry. On first use it prompts for your API key
and stores it in the profile's own credential store.

It sets `ANTHROPIC_CUSTOM_MODEL_OPTION` rather than `ANTHROPIC_MODEL`
deliberately: an environment variable outranks Claude Code's `model` setting,
but `/model` saves a switch *into* that setting — so setting `ANTHROPIC_MODEL`
would make an in-session model switch silently revert on the next launch. The
custom-model-option variable leaves the setting free and adds an entry to the
`/model` picker, which otherwise lists only Anthropic model names this endpoint
won't accept.

Built-in profiles can't be edited or removed. To vary one, record your own
profile under a different name.

## aiab opencode

```
aiab opencode config [--for DIR]                # show the overlay
aiab opencode config [--for DIR] PATH VALUE     # set a key
aiab opencode config [--for DIR] --unset PATH   # remove a key
```

Manages a per-directory opencode config overlay — for settings you want for
opencode in **one directory only**, most usefully a directory-specific provider
key or model. opencode resolves a provider's key **config > stored login
(`opencode auth login`) > environment variable**, so unlike [`aiab
env`](#aiab-env) a config file *can* override the shared login.

`aiab opencode config` writes a small `opencode.json` into the directory's
[state dir](concepts.md#per-directory-state-and-the-setup-script-aiab) (mounted
at `/aiab`, so it survives container recreation and never lands in your repo)
and points opencode at it by injecting `OPENCODE_CONFIG` for the opencode agent
(via [`aiab env`](#aiab-env)). opencode merges that file *above* its global
config, so the rest of your opencode setup — and the shared login in every other
directory — is untouched.

`PATH` is a dotted key path; `VALUE` is read as JSON when it parses (so
`true`/`false`/numbers work) and as a string otherwise:

```
aiab opencode config provider.openrouter.options.apiKey sk-or-...
aiab opencode config model anthropic/claude-sonnet-4-6
```

With no `PATH` it prints the overlay. `--unset PATH` removes a key, and removing
the last key drops the overlay file and the `OPENCODE_CONFIG` pointer. Changes
take effect the next time opencode starts. In a restricted directory, remember
to [`aiab net allow`](#aiab-net) a new provider's API domain.

## aiab monitor

```
aiab monitor [--for DIR] [--workshop NAME]
```

`aiab monitor` is the session control panel: a single pane with five tabs,
selected from the **Network** / **Domains** / **Mounts** / **Ports** /
**Limits** buttons in the header (or the `1`–`5` keys; `m`, `p`, and `l` also
jump to Mounts, Ports, and Limits), and a sixth, **Workshop** (`6` or `w`),
for a directory with workshops. The pane `aiab run --workshop` opens
leaves out Domains and Ports, since a workshop's traffic doesn't go through
aiab's proxy and the port scan only covers aiab's own containers. One header button is not a tab: see
[The Shell button](#the-shell-button).

### Network tab

The network tab turns the deny-then-rerun loop into a live conversation. It
tails the proxy logs for the directory's containers, and — while the monitor
is running — the proxy **holds** requests for domains in neither list instead
of refusing them: the console rings the terminal bell and prompts for a
decision.

The proxy logs scroll in the middle and each undecided host gets a row of
**Allow / 15m / Deny / Skip** buttons you can click — the mouse works inside
tmux too. The keyboard does the same job: `a`/`t`/`d`/`s` answer for the
oldest prompt, `q` quits.

Allow is permanent, 15m lapses after 15 minutes, Deny records a refusal (so
it won't ask again), Skip leaves the request to time out. The parked request
waits up to 60 seconds for the verdict and then proceeds or fails, so the
agent's `npm install` usually just works once you answer — no retry needed.
Without a monitor session attached the proxy keeps the old fail-fast
behaviour.

Sixty seconds is easy to miss in a pane you aren't looking at, so each parked
host is *also* raised as a desktop notification, carrying the same **Allow**
/ **15m** / **Deny** buttons — clicking one there decides the host without
going back to the terminal, and ignoring it is Skip. The notification is
withdrawn once the host is decided in the pane or the request gives up
waiting. If a click lands after that (the notification outlives the proxy's
wait) the rule is still recorded, so the agent's next attempt goes straight
through.

This needs `notify-send` on your `PATH` — `apt install libnotify-bin`.
Without it, or without a notification daemon to talk to, nothing is raised and
the pane and the bell are the whole UI, exactly as before.

### Waiting agents

The monitor also notices when the *agent* is waiting on you — its turn ended,
or it stopped to ask something — and says so on the desktop once the wait has
gone on for 15 seconds. Answering the agent (or the session ending) withdraws
the notification. The log line in the Network tab records it too.

This works for Claude and opencode. Either way the agent records "waiting
since" into the directory's state dir (mounted at `/aiab`) and the monitor —
which is on the host — reads it from there. The host's session bus is
deliberately *not* passed into the container; one file crossing the boundary
is the whole channel.

How the agent is made to record it is the agent's own mechanism:

- **Claude** — `aiab run` writes a managed-settings drop-in into the session
  container. Managed settings are a separate source from
  `~/.claude/settings.json`, and hooks from different sources are concatenated
  rather than overridden, so these hooks neither displace your own nor can be
  displaced by them. `aiab` claims one drop-in file,
  `50-aiab-attention.json`, not `/etc/claude-code/managed-settings.json`
  itself.
- **opencode** — a plugin, `aiab-attention.js`, mounted into opencode's global
  plugin directory alongside the `AGENTS.md` and slash commands this repo
  ships. It is overlaid as a single file, so plugins of your own in
  `~/.config/opencode/plugins/` are still loaded. It watches `session.idle`
  for the end of a turn and a permission being asked for a mid-turn ask, and
  ignores a subagent's session going idle — that is the middle of the turn you
  are watching, not a wait on you. opencode 2 rewrote the plugin API and will
  not run an opencode 1 plugin (or vice versa), so the file carries an
  entrypoint for each: one template serves both, and upgrading a container
  across the major does not cost you notifications.

The 15 seconds is aiab's own, not the agent's idle threshold — the container
side only records *when* the wait started, and the monitor decides when that
has gone on long enough. An agent repeating itself about a wait already
recorded — Claude's own "still waiting for your input" a minute after the turn
ended, a permission prompt raised again — changes nothing: the record stands
as it was, so the countdown is not restarted and neither is anything you had
already done about it.

Looking at the agent counts as noticing it. Neither Claude's hooks nor
opencode's plugin events can say when you focus a terminal or press a key —
both stop at "you answered" — but they don't have to, because the notification
is raised on the host and the terminal is on the host too. The monitor asks
tmux (which `aiab run` wraps the agent in anyway) which window each attached
client is showing, whether that client's terminal has focus, and when it last
received input. From that:

- a wait you are already looking at is never announced;
- a notification that is up is withdrawn the moment you look at the window;
- what looking is worth after that depends on what the agent is waiting for.
  A turn that has merely **ended** has nothing further to say, so seeing it is
  the end of the matter and it is never raised again. A **question** — a
  permission prompt, an elicitation — is not answered by being looked at, so
  walking away from one still unanswered starts the 15 seconds over, a glance
  not being an answer. That one exception aside: if you pressed a key while
  you were there, you are dealing with it in your own time, and it is not
  raised again either.

This needs tmux's `focus-events`, which is off by default: with it off tmux
never asks the terminal to report focus and every client looks permanently
focused. `aiab run` turns it on just before it attaches your terminal, which
is the only moment that works — tmux asks a terminal to start reporting focus
while it is working out what that terminal can do, once, as the client
attaches, so switching the option on later never reaches it. It is left on
afterwards: "off" is not aiab's to restore, since you may have set it and
another session may be relying on it. It is a server-wide option, the only
scope tmux has for it, so this applies to a tmux server that was yours rather
than one `aiab run` started.

Where focus can't be established at all — no tmux, or a terminal that has not
been seen to report focus, which includes a run started inside a tmux session
you were already attached to — every wait behaves exactly as it did before any
of this: announced once, 15 seconds in.

### Domains tab

The domains tab is where you revisit decisions already made. It lists every
domain currently allowed or denied for the directory, each as a row with
**Allow / 15m / Deny / ×** buttons: click **Allow** on a denied row to flip it
(or **Deny** on an allowed one), and **×** drops the rule entirely so the host
gets parked and re-prompted next time. A domain input at the bottom allows a
new domain up front, before the agent ever reaches for it. These are the same
records the Network-tab prompts write, so a parked request waiting on a domain
is released the moment you allow it here.

Each row also carries **what that rule has actually carried** this session —
`↑sent ↓received`, blank until something goes through it. A rule covers its
subdomains, so the figure for `github.com` includes the `codeload.github.com`
fetch it allowed. Overlapping rules each count the traffic they cover, so
`github.com` and `api.github.com` as separate rules both include the latter's
bytes: every row is right about its own rule, but the rows don't sum.

### Traffic figures

Restricted mode routes everything through aiab's proxy, which makes it the one
place that can see how much a session is really moving. The header totals it:

```
~/src/project · mode: restricted · net ↑1.2M ↓79M
```

The directory is written the way you would type it — a `~` for your home
directory — because it leads a line the figures come at the end of, and the
header is one row of a pane that is already carrying five tabs and the
[Shell button](#the-shell-button). On a narrow terminal the end of that line
is what goes first.

`net` is everything the *container* did — the agent talking to its own API,
`apt`, `npm`, `pip`, a `git clone`, a `curl`, and whatever you ran yourself
from [`aiab shell`](#aiab-shell). It is for the session: the counters live
with the proxy, so a new `aiab run` starts from zero.

Worth knowing what the numbers are and aren't:

- **Restricted mode only.** Open mode gives the container its own NIC and no
  proxy, so there is nothing on the host that sees the traffic; the figure is
  left off the header entirely rather than shown as a zero that would read as
  "nothing happened".
- **Bytes on the wire, by host.** A tunnelled request is ciphertext to the
  proxy, so traffic can be attributed to a host but never to a URL within it,
  and the figure includes TLS overhead.
- **Not a measure of what the agent costs.** Model usage is tokens, not
  bytes, and the two barely correlate — streamed responses are small while
  resubmitted context is large. For spend, ask the agent.
- **Not attributed to who caused it.** The proxy sees a container and a host,
  which is not enough to tell the agent's `apt` from one you ran yourself in a
  shell in there. An agent streaming completions does dominate the figure, so
  if you are watching for a surprise download, watch the per-rule figures on
  the [domains tab](#domains-tab) rather than the header total.
- A host that moved bytes under a rule you have since dropped still counts
  toward the header total but no longer has a row of its own.

### Mounts tab

The mounts tab lists the directory's extra mounts (the ones `aiab mount`
records). Each row has the path, a read-only/read-write toggle, and a remove
button; a path input at the bottom (with inline filesystem completion — accept
the ghost suggestion with Tab or →) adds a new one, read-only by default.
Edits go through the same persistent record as `aiab mount`/`aiab unmount`, so
they apply to every agent and survive container recreation, and they take
effect **live** on the running session container (no restart needed). It is
the point-and-click face of `aiab mount`/`aiab unmount`.

### Ports tab

The ports tab lists the TCP ports the session container is listening on (above
a low threshold, and excluding aiab's own proxy port) and offers to forward each
to the host — handy when the agent starts a dev server inside the container and
you want to hit it from your browser. Each port is a row you can forward or
drop.

### Limits tab

The limits tab shows the directory's CPU and memory limits, each editable inline
with a **Set** button. Changes are saved to the same record as
[`aiab limits`](#aiab-limits) and take effect on the next `aiab run` for the
directory.

### Workshop tab

Shown when the directory has workshops: ones
[`aiab run --workshop`](#running-in-a-workshop) has run agents in, and the
one named with `--workshop` (which `aiab run --workshop` passes to its
pane). It shows one workshop at a time; with more than one, the name at the
left cycles through them. Below it:

- the SDKs, as the definition lists them, flagged when the definition and
  the workshop differ: *not installed yet* (added to the definition, not
  applied) or *removed from the definition* (still installed). **×** takes
  an SDK out of the definition, and the input at the bottom adds one (`NAME`
  or `NAME CHANNEL`). Both only edit the definition, keeping its comments
  and layout;
- each plug and the slot it's connected to. **Disconnect** and **Connect**
  act on the workshop at once (`workshop disconnect`, and `workshop connect`
  to the system slot for the plug's interface). Workshop keeps these across
  refreshes. Connecting to any other slot is a job for `workshop connect`.

**Apply** applies the definition with `workshop refresh --in-place`, which
works when it only adds plugs or slots (or changes `cpus` or `memory`) and
otherwise fails, saying so. **Rebuild** applies it with `workshop refresh`,
which rebuilds the workshop when it needs to, discarding what's been done
inside it since it was last launched or refreshed and stopping what's
running in it, the agent included. So it takes a second press, within five
seconds, to go ahead. After either, mount plugs that came back pointing
somewhere else are pointed at the host directories they had before (the
agent's config, the git hooks, `aiab mount`s, and any you adopted
yourself), since definitions don't record them.

**Edit** opens the definition in `$VISUAL` or `$EDITOR` in a new tmux
window; **↻** re-reads the workshop, after you've changed it some other
way. The Workshop commands each button runs are printed in the Network
tab's log, along with what they said.

### The Shell button

To the right of the policy line, clear of the tabs because it acts rather than
switching what the pane shows, sits **Shell** (or `Shift-S` — lowercase `s`
answers Skip to a parked host). It opens, or switches to, a shell window in
the session container this pane is steering: the same window
[`aiab shell`](#aiab-shell) reaches, so the two find each other's rather than
opening one each. It is the pane's answer to "let me look in there myself".

The pane says in its log which window it opened or switched to, because the
switch is not always visible: in a session group the window joins every
terminal's window list, but only the session this pane belongs to follows it
there — so if a second terminal is attached to the same container, that one
stays where it was and reaches the shell with `C-b w`.

The button opens the shell as a window, the same as a plain `aiab shell`. To
keep this pane in view while you work in the shell, ask for it as a pane
instead — `aiab shell --pane` — which puts it in this window, above the
monitor (see [Keeping the monitor in view](#keeping-the-monitor-in-view)).

A stand-alone `aiab monitor` has nothing to offer here and says so: `aiab run`
is what tells the pane which container, and which kind of session, it is
attached to.

### Launching it

You rarely need to start it by hand: when a directory is restricted and
`tmux` is installed, `aiab run` automatically wraps the session — the agent
in the main pane, `aiab monitor` in a small pane below (inside an existing
tmux session it just splits the current window). The tmux sessions aiab
creates get the tmux `mouse` option switched on, so a click lands on the
monitor pane's buttons even while the agent pane has focus (and clicking a
pane focuses it); in your own tmux sessions aiab leaves the option alone,
so there you may need to focus the monitor pane first. Pass `--no-tmux` to
run bare, and run `aiab monitor` standalone in any terminal if you prefer
your own layout.

The session it creates is named `aiab-<container>`, so a second `aiab run` for
the same directory finds the first instead of starting an unrelated session. It
joins as a tmux **session group**: one shared window list with a window per
agent, but each terminal keeps its own current window. So both terminals can
see every agent running for the directory and switch between them (`C-b w`)
without moving the other terminal's view. When your agent exits, only your
session goes away — the other terminals and their agents carry on.

## aiab upgrade

```
aiab upgrade [AGENT ...] [--for DIR | --all | --template]
             [--system-packages | --no-system-packages]
```

Reinstalls agents in place, fetching their latest versions, without
recreating any container. With no `AGENT`, every agent.

- By default it upgrades the agents' containers for the current directory, or
  for `DIR` with `--for` (isolated-profile containers included).
- `--all` upgrades the agents' containers for every directory.
- `--template` upgrades the template containers new session containers are
  cloned from, including the per-release ones an agent picks up via
  [`aiab base`](#aiab-base). Existing session containers are not affected by
  this one.

Each upgrade re-runs the agent's installer. `--system-packages` also runs
`apt-get update` and `dist-upgrade` first; it is on by default for templates
and off for directory containers, where you may have installed things of your
own.

A stopped container is started for the upgrade and stopped again afterwards
(unless a session has started in it meanwhile). An agent already running in a
container carries on with the version it started with; restart it to pick up
the new one.

In a directory whose network is restricted, the upgrade goes through a proxy
of its own: the directory's rules apply, plus the domains the agent's installer
fetches from (for example GitHub releases for rhema, npm for copilot), which
are allowed only for the upgrade and never for the agent's own sessions. A
host the rules don't cover is refused at once rather than parked for `aiab
monitor` to ask about; the error names the proxy log, and `aiab net allow`
lets it through next time.

`aiab upgrade-templates [AGENT ...]`, the old name for `aiab upgrade
--template`, still works.

## aiab list

```
aiab list [--for DIR]
```

Lists the `aiab` session containers, and for each its working-directory source
mount, any extra mounts (added via `--add-mount`/`--add-mount-rw` or `aiab
mount`), and its network state (see [`aiab net`](#aiab-net)):

```
claude-myproj-ab12cd  [RUNNING]
  source: /home/me/myproj -> /work/myproj
  mount:  /home/me/ref    -> /work/ref (ro)
  network: restricted (2 allowed domains)
opencode-myproj-ef34gh  [STOPPED]
  source: /home/me/myproj -> /work/myproj
  network: open
```

The network line shows the directory's *recorded* policy; if the container
hasn't picked a mode change up yet (that happens when an agent next starts),
it's marked `applies on next run`.

The bare base/template containers are omitted. With `--for DIR`, shows only the
containers for that project directory. For the raw LXD view, use `aiab lxc
list`.

## aiab transcript-grep

```
aiab transcript-grep [-i] [-F] [--tools] PATTERN
```

Searches the session transcripts of every directory at once, for when you
remember what a session was about but not which project (or agent) it ran in.
Each directory's sessions live in its own [agent
home](concepts.md#how-it-works), so an agent's own resume picker only ever
sees the one directory's; this looks across all of them from the host.

PATTERN is a Python regular expression (`-F` for a literal string, `-i` to
ignore case). By default only the conversation is searched — your prompts and
the agent's replies. `--tools` adds tool calls and their output, which is
where an issue number or an error message often turns up, along with a lot
more noise.

Matching sessions are listed oldest first, so the newest is nearest the
prompt, each with its directory, title, the first few matches and the command
that resumes it:

```
/home/me/src/myproj  [claude]  2026-11-12 21:39
  Investigate netproxy counting issue
  user: why does the monitor count apt dist-upgrade traffic twice?
  ... and 5 more matches
  resume: cd /home/me/src/myproj && aiab run claude -- --resume ee48e7cc-…
```

Claude Code and opencode sessions are searched; Copilot's aren't yet.
opencode's database is opened read-only, so it is safe to search while
opencode is running. Subagents' own sessions are left out — what they found
comes back to the session that started them, and that's the one you'd
resume.

Sessions from before each directory had its own home are still in the shared
agent home; they are searched too, but listed with the transcript's file (for
opencode, the database and session id) and the container path they ran in,
since aiab no longer knows the host directory and can't resume them. Exits 1
when nothing matches.

## aiab gc

```
aiab gc
```

Removes every session container whose source directory no longer exists
(stopping it first if necessary), and prunes the recorded mounts, network
policies, base/limits/env records, and [state
dirs](concepts.md#per-directory-state-and-the-setup-script-aiab) of deleted
directories along with it. The base/template containers are never touched.

A directory that was *moved* rather than deleted looks exactly like a deleted
one from here, so `aiab gc` will reclaim its records — saved setup script and
session history included. Use [`aiab mv`](#aiab-mv) to move a project
directory, or to repair the records after moving one by hand. To reclaim one
directory's records while the directory is still there, use
[`aiab forget`](#aiab-forget).

## aiab lxc

```
aiab lxc <args...>
```

Runs `lxc --project aiab <args...>` — a convenience for poking at the containers
directly, e.g. `aiab lxc list` or `aiab lxc exec claude-myproj-abc123 -- bash`.
