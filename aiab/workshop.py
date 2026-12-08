"""Run agents in Canonical Workshop workshops (`aiab run --workshop`).

aiab is a frontend here, not a wrapper: the workshop and its definition are
the user's, written and edited the Workshop way (`workshop init`, the YAML in
.workshop/, `workshop refresh`), and every Workshop command works on them as
usual. What aiab adds on top:

- creates the workshop on demand in a directory that isn't a Workshop
  project yet, with a starter definition kept in aiab's state dir rather than
  the directory (Workshop's `--definitions`, not upstream yet); after that
  the definition is the user's and aiab never changes it;

- runs the agent, from the agent's Workshop SDK, with the arguments,
  environment and working directory `aiab run` would use;
- points the agent SDK's config plug at aiab's shared per-agent home, so the
  login aiab already has is reused;
- keeps the git guard's copy of .git/hooks behind a mount plug that the
  definition puts over /project/.git/hooks.

When something aiab needs is missing from the definition (the agent SDK, the
hooks plug) it says what to add rather than adding it.

Each Workshop command that changes something is echoed to stderr, so it's
clear what aiab did and how to do it by hand. Pointing a mount plug at an
existing directory while the workshop runs needs `workshop remount --adopt`,
which isn't upstream yet (see the remount-adopt branch of Workshop); set
AIAB_WORKSHOP to a `workshop` binary that has it.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import lxd
from . import state

# The workshop CLI to drive.
WORKSHOP_ENV = "AIAB_WORKSHOP"

# Where Workshop mounts the project inside every workshop.
PROJECT_TARGET = "/project"

# Where the git guard's hooks plug has to sit inside the workshop.
GIT_HOOKS_TARGET = "/project/.git/hooks"


class WorkshopError(Exception):
    """Something the user has to fix; the message says what."""


class NotAProject(WorkshopError):
    """The directory isn't in a Workshop project."""


# Workshop's error for a directory that isn't in a project (ErrNotProject).
_NOT_A_PROJECT = "not a project"

# The bases Workshop supports (workshop.SupportedBases, less 20.04, which
# `workshop init` no longer offers).
SUPPORTED_BASES = ("22.04", "24.04", "26.04")


@dataclass(frozen=True)
class AgentSdk:
    """The Workshop SDK an aiab agent maps to."""

    sdk: str
    # The SDK's mount plug for the agent's config directory, and where that
    # directory lives under aiab's shared per-agent home. None if the SDK has
    # none (the agent then logs in per workshop).
    config_plug: str | None = None
    config_dir: str | None = None


AGENT_SDKS: dict[str, AgentSdk] = {
    "claude": AgentSdk(
        "claude-code", config_plug="claude-config", config_dir=".claude"
    ),
    "copilot": AgentSdk("copilot"),
}


def agent_sdk(agent: str) -> AgentSdk:
    sdk = AGENT_SDKS.get(agent)
    if sdk is None:
        raise WorkshopError(
            f"no Workshop SDK is known for {agent!r}; "
            f"--workshop supports: {', '.join(sorted(AGENT_SDKS))}"
        )
    return sdk


@dataclass(frozen=True)
class Mount:
    """A mount plug of an installed SDK, as `workshop info` shows it."""

    sdk: str
    plug: str
    target: str
    # The host directory behind it, or None for a mount of something inside
    # the workshop.
    host_source: Path | None


@dataclass
class Info:
    """What aiab needs from `workshop info`."""

    project: Path
    sdks: dict[str, list[Mount]] = field(default_factory=dict)

    def mount(self, sdk: str, plug: str) -> Mount | None:
        return next((m for m in self.sdks.get(sdk, []) if m.plug == plug), None)

    def mount_at(self, target: str) -> Mount | None:
        for mounts in self.sdks.values():
            for m in mounts:
                if m.target == target:
                    return m
        return None


def _scalar(value: str) -> str:
    """Undo `workshop info`'s escaping of one value."""
    value = value.strip()
    if value in ("", "-", "–"):
        return ""
    if value.startswith('"'):
        # Go's strconv.Quote and YAML double-quoting; JSON reads both for
        # anything a path is likely to contain.
        return str(json.loads(value))
    if value.startswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _host_path(value: str) -> Path:
    # info contracts the home directory to ~.
    return Path(os.path.expanduser(value))


def parse_info(text: str) -> Info:
    """Parse `workshop info` output: indented `key: value` lines.

    The layout parsed (see cmd/workshop/info.go in Workshop):

        project:   ~/src/foo
        sdks:
          claude-code:
            mounts:
              claude-config:
                host-source:      ~/...
                workshop-target:  /home/workshop/.claude
    """
    project: Path | None = None
    sdks: dict[str, list[Mount]] = {}
    top: str | None = None
    sdk: str | None = None
    plug: str | None = None
    section: str | None = None
    fields: dict[str, str] = {}

    def flush() -> None:
        if sdk is not None and plug is not None and "workshop-target" in fields:
            source = fields.get("host-source")
            sdks[sdk].append(
                Mount(
                    sdk=sdk,
                    plug=plug,
                    target=fields["workshop-target"],
                    host_source=_host_path(source) if source else None,
                )
            )
        fields.clear()

    for line in text.splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, _, value = line.strip().partition(":")
        if indent == 0:
            flush()
            top, sdk, plug = key, None, None
            if key == "project":
                project = _host_path(_scalar(value))
        elif top != "sdks":
            continue
        elif indent == 2:
            flush()
            sdk, plug, section = key, None, None
            sdks[sdk] = []
        elif indent == 4:
            flush()
            plug, section = None, key
        elif indent == 6 and section == "mounts":
            flush()
            plug = key
        elif indent == 8 and section == "mounts":
            fields[key] = _scalar(value)
    flush()

    if project is None:
        raise WorkshopError("couldn't find the project in `workshop info` output")
    return Info(project=project, sdks=sdks)


Runner = Callable[..., subprocess.CompletedProcess]


def _echo(cmd: list[str]) -> None:
    print(f"+ {shlex.join(cmd)}", file=sys.stderr)


@dataclass
class Workshop:
    """A workshop of the project containing `cwd`, driven through the CLI."""

    name: str
    cwd: Path
    runner: Runner = subprocess.run
    binary: str = field(
        default_factory=lambda: os.environ.get(WORKSHOP_ENV, "workshop")
    )
    echo: Callable[[list[str]], None] = _echo

    def _cmd(self, subcommand: str, *args: str) -> list[str]:
        return [self.binary, subcommand, *args]

    def _query(self, subcommand: str, *args: str) -> str:
        cmd = self._cmd(subcommand, *args)
        try:
            r = self.runner(
                cmd, cwd=self.cwd, check=True, text=True, capture_output=True
            )
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            error = NotAProject if _NOT_A_PROJECT in stderr else WorkshopError
            raise error(f"{shlex.join(cmd)} failed: {stderr}")
        return r.stdout

    def _change(self, subcommand: str, *args: str) -> None:
        # Changes are echoed and their output (progress, errors) goes straight
        # to the terminal, as if the user had typed them.
        cmd = self._cmd(subcommand, *args)
        self.echo(cmd)
        try:
            self.runner(cmd, cwd=self.cwd, check=True)
        except subprocess.CalledProcessError:
            raise WorkshopError(f"{shlex.join(cmd)} failed")

    def status(self) -> str | None:
        """The workshop's status ("Off" if defined but not launched), or None
        if the project has no such workshop."""
        for line in self._query("list", "--no-headers").splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] == self.name:
                return fields[1]
        return None

    def info(self) -> Info:
        return parse_info(self._query("info", self.name))

    def launch(self, definitions: Path | None = None) -> None:
        if definitions is None:
            self._change("launch", self.name)
        else:
            self._change("launch", "--definitions", str(definitions), self.name)

    def start(self) -> None:
        self._change("start", self.name)

    def adopt(self, mount: Mount, source: Path) -> None:
        self._change(
            "remount", "--adopt", f"{self.name}/{mount.sdk}:{mount.plug}", str(source)
        )

    def exec_argv(self, command: list[str], env: dict[str, str], cwd: str) -> list[str]:
        envargs = [a for k, v in sorted(env.items()) for a in ("--env", f"{k}={v}")]
        return self._cmd("exec", "--cwd", cwd, *envargs, self.name, "--", *command)


def definitions_dir(work_dir: Path) -> Path:
    """Where aiab keeps the definitions of a workshop project it created, so
    that nothing is written to the directory itself."""
    return state.dir_state_dir(work_dir) / "workshop"


def starter_definition(name: str, base: str, sdk: AgentSdk, git_hooks: bool) -> str:
    """The definition aiab writes for a workshop it creates on demand.

    aiab writes it once; from then on it's the user's, like one written by
    `workshop init`.
    """
    lines = [
        "# Created by `aiab run --workshop`. aiab doesn't change this file again:",
        f"# edit it as you like, then run `workshop refresh {name}` to apply it.",
        f"name: {name}",
        f"base: ubuntu@{base}",
        "sdks:",
        f"  - name: {sdk.sdk}",
    ]
    if git_hooks:
        lines += [
            "    plugs:",
            "      # For aiab's git guard: aiab points this at its own copy of",
            "      # .git/hooks, so hooks installed in the workshop don't run on",
            "      # the host. Leave it out to share the hooks directory.",
            "      git-hooks:",
            "        interface: mount",
            f"        workshop-target: {GIT_HOOKS_TARGET}",
        ]
    return "\n".join(lines) + "\n"


def create(ws: Workshop, sdk: AgentSdk, git_guard: bool) -> None:
    """Create workshop ws.name for ws.cwd, with its definition in aiab's
    state dir, and launch it."""
    base = state.get_base(ws.cwd)
    if base not in SUPPORTED_BASES:
        raise WorkshopError(
            f"Workshop has no ubuntu@{base} base (this directory's `aiab base`); "
            f"it supports {', '.join(SUPPORTED_BASES)}"
        )
    defs = definitions_dir(ws.cwd)
    path = defs / ".workshop" / f"{ws.name}.yaml"
    if path.exists():
        raise WorkshopError(
            f"{path} exists, but Workshop doesn't know workshop {ws.name!r}; "
            f"move it out of the way to have aiab create a new one"
        )
    git_hooks = git_guard and (ws.cwd / ".git").is_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(starter_definition(ws.name, base, sdk, git_hooks))
    print(
        f"Created the definition of workshop {ws.name!r} in {path}\n"
        f"(outside {ws.cwd}, so nothing is added to it). It's yours to edit; "
        f"run `workshop refresh {ws.name}` after changing it.",
        file=sys.stderr,
    )
    # --definitions registers the project with its definitions in defs, so
    # every later command finds them on its own.
    ws.launch(definitions=defs)


def bring_up(ws: Workshop, sdk: AgentSdk, git_guard: bool) -> Info:
    """Make sure the workshop exists, is running and has the agent SDK;
    return its info.

    A workshop is only created on demand where that doesn't mean writing to
    someone's definitions: when the directory isn't in a Workshop project
    yet, or is one aiab created.
    """
    try:
        status = ws.status()
    except NotAProject:
        create(ws, sdk, git_guard)
        status = ws.status()
    else:
        if status is None and (definitions_dir(ws.cwd) / ".workshop").is_dir():
            create(ws, sdk, git_guard)
            status = ws.status()
    if status is None:
        raise WorkshopError(
            f"this project has no workshop {ws.name!r} (see `workshop list`). "
            f"To create one with the agent in it:\n\n"
            f"  workshop init {ws.name} --sdks {sdk.sdk}"
        )
    if status == "Off":
        ws.launch()
        status = ws.status()
    if status != "Ready":
        ws.start()

    info = ws.info()
    if sdk.sdk not in info.sdks:
        raise WorkshopError(
            f"workshop {ws.name!r} doesn't have the {sdk.sdk} SDK. Add it to the "
            f"`sdks:` list in its definition:\n\n"
            f"  - name: {sdk.sdk}\n\n"
            f"and run `workshop refresh {ws.name}`. Adding an SDK rebuilds the "
            f"workshop, discarding changes made in it since the last launch or "
            f"refresh."
        )
    return info


def adoptions(
    ws: Workshop, info: Info, agent: str, sdk: AgentSdk, git_guard: bool
) -> list[tuple[Mount, Path]]:
    """The mount plugs aiab points at host directories, and where."""
    result: list[tuple[Mount, Path]] = []

    if sdk.config_plug and sdk.config_dir:
        mount = info.mount(sdk.sdk, sdk.config_plug)
        if mount is None:
            print(
                f"Warning: the {sdk.sdk} SDK has no {sdk.config_plug!r} plug; "
                f"the agent won't share aiab's login.",
                file=sys.stderr,
            )
        else:
            result.append((mount, lxd.agent_home_dir(agent) / sdk.config_dir))

    if git_guard and (info.project / ".git").is_dir():
        mount = info.mount_at(GIT_HOOKS_TARGET)
        if mount is None:
            raise WorkshopError(
                f"the git guard needs a mount plug over {GIT_HOOKS_TARGET} in "
                f"workshop {ws.name!r}, so the agent can't add hooks that run on "
                f"the host. Add it to the {sdk.sdk} entry in the definition:\n\n"
                f"  - name: {sdk.sdk}\n"
                f"    plugs:\n"
                f"      git-hooks:\n"
                f"        interface: mount\n"
                f"        workshop-target: {GIT_HOOKS_TARGET}\n\n"
                f"and run `workshop refresh {ws.name}`, or pass --no-git-guard."
            )
        result.append((mount, state.git_guard_dir(info.project) / "hooks"))

    return result


def adopt_all(ws: Workshop, wanted: list[tuple[Mount, Path]]) -> None:
    """Point each plug at its host directory, unless it already is."""
    for mount, source in wanted:
        if mount.host_source == source:
            continue
        source.mkdir(parents=True, exist_ok=True)
        ws.adopt(mount, source)


def workshop_cwd(info: Info, cwd: Path) -> str:
    """Where `cwd` on the host is inside the workshop."""
    try:
        rel = cwd.relative_to(info.project)
    except ValueError:
        return PROJECT_TARGET
    return str(Path(PROJECT_TARGET) / rel) if rel.parts else PROJECT_TARGET
