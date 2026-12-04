# Configuration

There are three distinct configuration layers around the sandbox:

- **Versioned config overlays** — global instructions and custom commands,
  shipped from this repo and bind-mounted into every session for an agent.
- **Per-directory configuration** — environment variables and opencode settings
  scoped to a single project directory, for things like a directory-specific
  API key.
- **Named execution variants** — profiles selected for an individual run, for
  provider/runtime environment, additional API domains, and optionally a
  separate credential and session identity.

Profiles do not replace the agent's own configuration system. Use the native
Claude, opencode, or Copilot configuration mechanisms for agent behavior and
settings that are not runtime concerns coordinated by aiab.

In all cases your **credentials are kept separate** from versioned config: they
live in the per-agent config dir (`~/.local/share/aiab/<agent>/home/...`) and are
never part of the repo.

- [Versioned Claude config (CLAUDE.md + slash commands)](#versioned-claude-config-claudemd--slash-commands)
- [Versioned opencode config (AGENTS.md + commands)](#versioned-opencode-config-agentsmd--commands)
- [Versioned Copilot config (copilot-instructions.md + a custom agent)](#versioned-copilot-config-copilot-instructionsmd--a-custom-agent)
- [Versioned Rhema Code config (USER.md)](#versioned-rhema-code-config-usermd--a-skill)
- [Per-directory configuration](#per-directory-configuration)

## Versioned Claude config (CLAUDE.md + slash commands)

The `agent-config/claude/` directory in this repo is the source of truth for the global
config you want available in every Claude session:

```
agent-config/claude/
  CLAUDE.md        -> mounted at ~/.claude/CLAUDE.md  (global instructions)
  commands/        -> mounted at ~/.claude/commands/  (custom /slash commands)
```

`aiab run claude` bind-mounts these into the session container's `~/.claude` as
LXD devices, sourced from this repo's own location (found via the launcher's
real path, so it works no matter which project directory you're running in).
Because it's a bind mount, the files are the *same* on the host and in the
container — edit them here and commit, or edit them from inside a session;
either way the change is reflected in both and tracked by git.

Why not just symlink them into the config dir? The config dir is mounted into
the container, so a symlink there would have to resolve to a path that exists
*inside* the container — but this repo is only mounted (at `/work/<basename>`)
when it happens to be the working directory, so the link would dangle in every
other session. Bind-mounting sidesteps that entirely.

Notes:

- Your **credentials** are *not* versioned — they stay in the per-agent
  shared store (`~/.local/share/aiab/claude/home/.claude/`), from which they're
  mounted into every directory's container; only `CLAUDE.md` and `commands/`
  are overlaid from the repo. The rest of the container's home is
  [per-directory](concepts.md#how-it-works).
- Profile sessions get the overlay too: a profile changes how an agent runs, not
  which agent is installed, so `aiab run --profile openrouter claude` is still
  `claude` as far as the overlay is concerned.
- Missing entries are skipped, so it's fine to delete
  `agent-config/claude/CLAUDE.md` or leave `agent-config/claude/commands/`
  empty.

## Versioned opencode config (AGENTS.md + commands)

The `agent-config/opencode/` directory plays the same role for `aiab run opencode`,
bind-mounted into the container's `~/.config/opencode`:

```
agent-config/opencode/
  AGENTS.md       -> mounted at ~/.config/opencode/AGENTS.md       (global instructions)
  commands/       -> mounted at ~/.config/opencode/commands/       (custom commands)
```

`AGENTS.md` is opencode's equivalent of `CLAUDE.md` (auto-loaded as global
instructions). As with the Claude overlay, credentials are *not* versioned (they
stay in `~/.local/share/aiab/opencode/home/.local/share/opencode/auth.json`),
and missing entries are skipped.

`opencode.json` is *not* versioned in this repo. On first run, `aiab run
opencode` writes a permissive config —

```json
{ "$schema": "https://opencode.ai/config.json", "permission": "allow" }
```

— to `~/.local/share/aiab/opencode/home/.config/opencode/opencode.json`, which
is inside the bind-mounted home so it needs no separate overlay. The
`"permission": "allow"` setting lets opencode run without permission prompts
(opencode has no Claude-style `--dangerously-skip-permissions` flag; this is the
equivalent), safe for the same reason — the container can only see the
directories you've mounted into it. It's only written when absent, so you can
edit it (e.g. to add MCP servers) and your changes persist.

To override opencode config in **one directory only** (a different key or model
there), use [`aiab opencode config`](commands.md#aiab-opencode) — see
[Per-directory configuration](#per-directory-configuration) below.

## Versioned Copilot config (copilot-instructions.md + a custom agent)

The `agent-config/copilot/` directory plays the same role for `aiab run copilot`,
bind-mounted into the container's `~/.copilot`:

```
agent-config/copilot/
  copilot-instructions.md  -> mounted at ~/.copilot/copilot-instructions.md  (global instructions)
  agents/                   -> mounted at ~/.copilot/agents/                  (custom agents)
```

`copilot-instructions.md` is Copilot CLI's equivalent of `CLAUDE.md`/`AGENTS.md`
(auto-loaded as global instructions). Credentials are not versioned (they stay
in `~/.local/share/aiab/copilot/home/...`), and missing entries are skipped.

Copilot CLI has no Claude/opencode-style mechanism where dropping a file in a
commands directory creates a same-named `/slash-command` — there's no
filename-to-command mapping, and custom agent files don't take arguments the
way `$ARGUMENTS` does in the Claude/opencode commands. The closest equivalent
it does have is a **custom agent**: a `*.agent.md` file in `~/.copilot/agents/`,
selected interactively with `/agent` or via `copilot --agent <name>`. So
`agent-config/copilot/agents/setup-container.agent.md` carries the same instructions as
the Claude/opencode `/setup-container` command, but you reach it by picking
"setup-container" from `/agent` rather than typing `/setup-container`.
`repo-role` isn't ported at all — it exists to set per-repo latitude in
Claude Code's own persistent memory system, which Copilot CLI has no
equivalent of.

## Versioned Rhema Code config (USER.md + a skill)

The `agent-config/rhema/` directory plays the same role for `aiab run rhema`:

```
agent-config/rhema/
  USER.md                  -> mounted at ~/.config/rhema/USER.md                  (global instructions)
  skills/setup-container/  -> mounted at ~/.config/rhema/skills/setup-container/  (a skill)
```

`USER.md` is Rhema Code's equivalent of `CLAUDE.md`/`AGENTS.md`: its contents
are rendered verbatim into every session's system prompt (`rhema system show`
prints the result). Rhema only reads the file, so overlaying it inside the
shared `~/.config/rhema/` is safe even though rhema rewrites its other files
there by renaming temp files over them. A `USER.md` you had written into the
shared config is hidden by the overlay; move anything you want to keep into
`agent-config/rhema/USER.md`. Credentials (`secrets.age`, `secrets.key`) are
not versioned.

Rhema has no filename-triggered slash commands; its closest equivalent is a
**skill**, a folder holding a `SKILL.md` whose `description` is the trigger the
model sees. So `setup-container` ships as a skill carrying the same
instructions as the Claude/opencode `/setup-container` command, and you reach
it by asking rhema to set up the container rather than typing a command.
`repo-role` isn't ported, for the same reason as with Copilot.

## Profiles and per-directory configuration

A profile is selected with `aiab run --profile NAME`; it is not stored against a
project directory. Profiles are useful when provider, network, and credential
selection need to travel together across directories. They support agent scope,
environment variables, additional restricted-mode domains, and optional
credential/session isolation. They do not manage the agent's complete config
surface.

The directory-specific settings below are more specific than a profile. In
particular, directory environment variables override profile environment
variables.

### Per-directory configuration

Beyond the repo-wide overlays, two commands record configuration scoped to a
single project directory (kept in `~/.local/share/aiab/`, keyed by the resolved
path, and applied on the next `aiab run` there):

- [`aiab env`](commands.md#aiab-env) injects environment variables into the
  agent process — directory-wide, or scoped to one agent with `--agent`. This is
  the way to give an agent a directory-specific value of anything it reads from
  the environment, including credentials. For example, a different OpenRouter key
  in one directory:

  ```
  aiab env set --agent claude ANTHROPIC_AUTH_TOKEN sk-or-...
  ```

  A directory's variables also override a [profile's](commands.md#aiab-profile),
  which is how you vary one setting of a profile in a single directory without
  defining a new profile.

- [`aiab opencode config`](commands.md#aiab-opencode) sets keys in a
  per-directory opencode config overlay (e.g. a provider key or model). opencode
  resolves a key **config > stored login > environment variable**, so — unlike a
  plain env var, which loses to the shared `opencode auth login` — a config file
  overrides the login for that directory while every other directory keeps the
  shared one:

  ```
  aiab opencode config provider.openrouter.options.apiKey sk-or-...
  ```

Neither writes anything into your repo: the records live in aiab's state, and
the opencode overlay file lives in the directory's
[state dir](concepts.md#per-directory-state-and-the-setup-script-aiab).
