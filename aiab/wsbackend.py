"""Run agents in Canonical Workshop workshops (experimental).

This is a prototype of aiab as a wrapper around Workshop, behind `aiab wrun`.
It relies on three Workshop features that are not upstream yet (see the
`aiab-features` branch of Workshop):

- `--definitions DIR`: the workshop definition lives in this directory's aiab
  state dir, not in the project, so nothing is written to the repo.
- refreshes that only add plugs apply in place, so recording a new mount
  doesn't rebuild the workshop and throw away what was installed in it.
- `remount --adopt`: a mount plug can be pointed at an existing host
  directory (a checkout, aiab's own state) while the workshop is running.

What it maps, per directory and agent:

- the agent comes from its Workshop SDK (AGENT_SDKS), not aiab's installer;
- the project directory is Workshop's own /project mount;
- each mount recorded with `aiab mount` is a mount plug grafted onto a small
  in-project SDK ("aiab") in the definition, adopted onto the host directory;
- the agent's config plug is adopted onto aiab's shared per-agent home, so
  the existing login is reused;
- the git guard covers .git/hooks only (a mount plug can't shadow the single
  file .git/config);
- resource limits are the definition's cpus/memory.

Not mapped: the egress allowlist (Workshop has no way to take the network
away yet), the attention/monitor channel, clipboard, profiles, the delayed
stopper.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import lxd
from . import state
from . import StrPath

# The workshop CLI to drive. Point it at a build of Workshop's aiab-features
# branch (e.g. from `go tool try`) with AIAB_WORKSHOP.
WORKSHOP_ENV = "AIAB_WORKSHOP"

# The in-project SDK that mount plugs are grafted onto. Plugs have to belong
# to a regular SDK, and grafting them in the definition (rather than listing
# them in this SDK's own sdk.yaml) keeps the SDK's content unchanged, so a new
# mount is an in-place refresh rather than a rebuild.
AIAB_SDK = "aiab"
AIAB_SDK_YAML = f"""\
name: {AIAB_SDK}
summary: Mount points managed by aiab
"""

# The bases Workshop accepts (sdk.AllowedBases in Workshop).
SUPPORTED_BASES = ("ubuntu@20.04", "ubuntu@22.04", "ubuntu@24.04", "ubuntu@26.04")

# Where the git guard's hooks plug sits inside the workshop.
GIT_HOOKS_PLUG = "git-hooks"
GIT_HOOKS_TARGET = "/project/.git/hooks"


@dataclass(frozen=True)
class AgentSdk:
    """The Workshop SDK an aiab agent maps to."""

    sdk: str
    channel: str = "latest/stable"
    # The SDK's mount plug for the agent's config directory, and where that
    # directory lives under aiab's shared per-agent home. Adopting the plug
    # onto it reuses the login aiab already has. None if the SDK has none.
    config_plug: str | None = None
    config_dir: str | None = None


AGENT_SDKS: dict[str, AgentSdk] = {
    "claude": AgentSdk(
        "claude-code", config_plug="claude-config", config_dir=".claude"
    ),
    "copilot": AgentSdk("copilot"),
}


@dataclass(frozen=True)
class MountPlug:
    """A mount plug aiab grafts onto its SDK, and the host directory behind it."""

    plug: str
    target: str
    source: Path
    readonly: bool


def workshop_binary() -> str:
    return os.environ.get(WORKSHOP_ENV, "workshop")


def workshop_name(agent: str) -> str:
    """The workshop's name: one workshop per agent per directory.

    Workshop names are lowercase letters, digits and single hyphens, starting
    with a letter; aiab's agent names already are.
    """
    return agent


def definitions_dir(work_dir: StrPath) -> Path:
    """The directory holding this directory's workshop definitions."""
    return state.dir_state_dir(work_dir) / "workshop"


def mount_plug_name(source: StrPath) -> str:
    """A stable, valid plug name for a mounted host directory."""
    digest = hashlib.sha256(str(source).encode()).hexdigest()[:12]
    return f"mount-{digest}"


def mount_plugs(work_dir: Path, git_guard: bool) -> list[MountPlug]:
    """The mount plugs a directory's workshop needs, from aiab's records."""
    plugs = [
        MountPlug(
            plug=mount_plug_name(m["source"]),
            target=f"/work/{Path(m['source']).name}",
            source=Path(m["source"]),
            readonly=m["readonly"],
        )
        for m in state.get_mounts(work_dir)
    ]
    if git_guard and (work_dir / ".git").is_dir():
        plugs.append(
            MountPlug(
                plug=GIT_HOOKS_PLUG,
                target=GIT_HOOKS_TARGET,
                source=state.git_guard_dir(work_dir) / "hooks",
                readonly=False,
            )
        )
    return plugs


def render_definition(
    name: str,
    base: str,
    limits: state.ResourceLimits,
    agent_sdk: AgentSdk,
    plugs: list[MountPlug],
) -> str:
    """The workshop definition, as YAML text.

    Written by hand rather than through a YAML library: aiab is stdlib-only,
    and every value here is either a fixed word or a path we quote.
    """
    lines = [
        f"name: {name}",
        f"base: ubuntu@{base}",
        f"cpus: {limits['cpu']}",
        f"memory: {limits['memory']}",
        "sdks:",
        f"  - name: {agent_sdk.sdk}",
        f"    channel: {agent_sdk.channel}",
        f"  - name: project-{AIAB_SDK}",
    ]
    if plugs:
        lines.append("    plugs:")
        for p in plugs:
            lines += [
                f"      {p.plug}:",
                "        interface: mount",
                f"        workshop-target: {_quote(p.target)}",
                f"        read-only: {'true' if p.readonly else 'false'}",
            ]
    return "\n".join(lines) + "\n"


def _quote(value: str) -> str:
    # JSON strings are valid YAML double-quoted scalars.
    return json.dumps(value)


def write_definitions(defs: Path, name: str, definition: str) -> bool:
    """Write the definition and the aiab SDK; return whether either changed."""
    changed = False
    for path, text in (
        (defs / ".workshop" / f"{name}.yaml", definition),
        (defs / ".workshop" / AIAB_SDK / "sdk.yaml", AIAB_SDK_YAML),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
            changed = True
    return changed


Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class Workshop:
    """One directory's workshop for one agent, driven through the CLI."""

    work_dir: Path
    defs: Path
    name: str
    runner: Runner = subprocess.run
    binary: str = field(default_factory=workshop_binary)

    def _cmd(self, subcommand: str, *args: str) -> list[str]:
        # exec stops parsing flags at the first positional argument, so the
        # project flags go straight after the subcommand.
        return [
            self.binary,
            subcommand,
            "--project",
            str(self.work_dir),
            "--definitions",
            str(self.defs),
            *args,
        ]

    def _run(self, subcommand: str, *args: str) -> subprocess.CompletedProcess:
        cmd = self._cmd(subcommand, *args)
        return self.runner(cmd, check=True, text=True, capture_output=True)

    def status(self) -> str:
        """The workshop's status, e.g. "Ready", "Stopped"; "Off" if not launched."""
        out = self._run("list").stdout
        for line in out.splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 2 and fields[0] == self.name:
                return fields[1]
        return "Off"

    def launch(self) -> None:
        self._run("launch", self.name)

    def start(self) -> None:
        self._run("start", self.name)

    def refresh(self) -> None:
        self._run("refresh", self.name)

    def adopt(self, sdk: str, plug: str, source: Path) -> None:
        self._run("remount", "--adopt", f"{self.name}/{sdk}:{plug}", str(source))

    def exec_argv(self, command: list[str], env: dict[str, str], cwd: str) -> list[str]:
        envargs = [arg for k, v in sorted(env.items()) for arg in ("--env", f"{k}={v}")]
        return self._cmd("exec", "--cwd", cwd, *envargs, self.name, "--", *command)


def _applied_path(defs: Path) -> Path:
    return defs / "adopted"


def _load_applied(defs: Path) -> set[str]:
    try:
        return set(_applied_path(defs).read_text().splitlines())
    except FileNotFoundError:
        return set()


def _save_applied(defs: Path, applied: set[str]) -> None:
    _applied_path(defs).write_text("".join(f"{a}\n" for a in sorted(applied)))


def ensure(
    ws: Workshop,
    definition_changed: bool,
    adoptions: list[tuple[str, str, Path]],
) -> None:
    """Bring the workshop up to date and running.

    adoptions are (sdk, plug, host source) triples to point at existing host
    directories. They're remembered in the definitions dir, so each is only
    requested once per workshop; a fresh launch forgets them.
    """
    status = ws.status()
    applied = _load_applied(ws.defs)
    launched = False
    if status == "Off":
        print(f"Launching workshop {ws.name!r} ...", file=sys.stderr)
        ws.launch()
        applied = set()
        launched = True
        status = ws.status()
    if status != "Ready":
        ws.start()
    if definition_changed and not launched:
        # refresh needs a Ready workshop. With Workshop's in-place refresh,
        # a definition that only gained mount plugs (or changed limits) is
        # applied live; anything else still rebuilds it.
        ws.refresh()

    for sdk, plug, source in adoptions:
        key = f"{sdk}:{plug} {source}"
        if key in applied:
            continue
        source.mkdir(parents=True, exist_ok=True)
        ws.adopt(sdk, plug, source)
        applied.add(key)
    _save_applied(ws.defs, applied)


def prepare(
    agent: str,
    work_dir: Path,
    base: str,
    git_guard: bool,
    runner: Runner = subprocess.run,
) -> Workshop:
    """Write this directory's definition and bring its workshop up."""
    agent_sdk = AGENT_SDKS.get(agent)
    if agent_sdk is None:
        raise ValueError(
            f"no Workshop SDK is known for {agent!r}; "
            f"supported: {', '.join(sorted(AGENT_SDKS))}"
        )
    defs = definitions_dir(work_dir)
    name = workshop_name(agent)
    plugs = mount_plugs(work_dir, git_guard)
    definition = render_definition(
        name, base, state.get_limits(work_dir), agent_sdk, plugs
    )
    changed = write_definitions(defs, name, definition)

    adoptions = [(AIAB_SDK, p.plug, p.source) for p in plugs]
    if agent_sdk.config_plug and agent_sdk.config_dir:
        adoptions.append(
            (
                agent_sdk.sdk,
                agent_sdk.config_plug,
                lxd.agent_home_dir(agent) / agent_sdk.config_dir,
            )
        )

    ws = Workshop(work_dir=work_dir, defs=defs, name=name, runner=runner)
    ensure(ws, changed, adoptions)
    return ws
