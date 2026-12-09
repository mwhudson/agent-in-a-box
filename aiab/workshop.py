"""Run agents in Canonical Workshop workshops (`aiab run --workshop`).

aiab is a frontend here, not a wrapper: the workshop and its definition are
the user's, written and edited the Workshop way (`workshop init`, the YAML in
.workshop/, `workshop refresh`), and every Workshop command works on them as
usual. aiab only changes the definition when asked to. What it adds:

- creates the workshop on demand in a directory that isn't a Workshop
  project yet, with a starter definition kept in aiab's state dir rather than
  the directory (Workshop's `--definitions`, not upstream yet); after that
  the definition is the user's;
- `aiab mount`/`aiab unmount` and the monitor's mounts view add and remove
  mount plugs in the definitions of the workshops `aiab run --workshop` has
  used for the directory: an edit that keeps the file's comments and layout,
  said out loud, applied in place (`workshop refresh --in-place`) when that's
  possible and left for the user to apply when it would rebuild;
- the monitor's Workshop tab shows a workshop's SDKs and plug connections,
  connects and disconnects plugs, adds and removes SDKs in the definition,
  and applies the definition (in place, or by a rebuild the user confirms);

- runs the agent, from the agent's Workshop SDK, with the arguments,
  environment and working directory `aiab run` would use;
- gets the agent its login from the host keyring through Workshop's secret
  interface: the starter definition declares a secret slot, aiab connects
  the agent SDK's secret plug to it when it creates the workshop, and says
  what's missing (slot, connection, keyring item) when the agent won't get
  it. aiab's own shared logins aren't used;
- keeps the git guard's copy of .git/hooks behind a mount plug that the
  definition puts over /project/.git/hooks.

When something `aiab run` needs is missing from an existing definition (the
agent SDK, the hooks plug) it says what to add rather than adding it.

Each Workshop command that changes something is echoed to stderr, so it's
clear what aiab did and how to do it by hand. Pointing a mount plug at an
existing directory while the workshop runs needs `workshop remount --adopt`,
which isn't upstream yet (see the remount-adopt branch of Workshop); set
AIAB_WORKSHOP to a `workshop` binary that has it.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import WORK_PREFIX
from . import state

# The workshop CLI to drive.
WORKSHOP_ENV = "AIAB_WORKSHOP"


def environment() -> dict[str, str]:
    """The variables that say which Workshop to use: AIAB_WORKSHOP (which
    CLI) and the WORKSHOP_* ones (which daemon, e.g. WORKSHOP_SOCKET for a
    development workshopd).

    aiab carries these over to what it runs under tmux, which otherwise gets
    the tmux server's environment rather than the caller's: a session or
    pane started from an existing server would quietly drive a different
    Workshop.
    """
    return {
        k: v
        for k, v in sorted(os.environ.items())
        if k == WORKSHOP_ENV or k.startswith("WORKSHOP_")
    }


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

# How `workshop refresh --in-place` says the definition needs a rebuild.
CANNOT_REFRESH_IN_PLACE = "cannot refresh in place"

# The bases Workshop supports (workshop.SupportedBases, less 20.04, which
# `workshop init` no longer offers).
SUPPORTED_BASES = ("22.04", "24.04", "26.04")


@dataclass(frozen=True)
class AgentSdk:
    """The Workshop SDK an aiab agent maps to."""

    sdk: str
    # The SDK's secret plug for the agent's login, the system slot aiab
    # declares for it, and the attributes of the host keyring item that slot
    # looks up. None if the SDK has no such plug: the agent then logs in
    # inside the workshop, which keeps the login in the SDK's config plug.
    secret_plug: str | None = None
    secret_slot: str | None = None
    keyring: tuple[tuple[str, str], ...] = ()
    # The command, in the workshop, that makes a login to put in the keyring.
    login_command: str = ""


AGENT_SDKS: dict[str, AgentSdk] = {
    # The claude-code SDK's wrapper exports the oauth-token secret, a token
    # from `claude setup-token`, as CLAUDE_CODE_OAUTH_TOKEN. The keyring item
    # is the one the SDK's README has you store.
    "claude": AgentSdk(
        "claude-code",
        secret_plug="oauth-token",
        secret_slot="claude-oauth",
        keyring=(("service", "claude-code"),),
        login_command="claude setup-token",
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
    # Where the project's definitions are, if not in the project itself.
    definitions: Path | None = None

    def mount(self, sdk: str, plug: str) -> Mount | None:
        return next((m for m in self.sdks.get(sdk, []) if m.plug == plug), None)

    def plug_mount(self, plug: str) -> Mount | None:
        """The mount of a plug by that name, whichever SDK it's on."""
        for mounts in self.sdks.values():
            for m in mounts:
                if m.plug == plug:
                    return m
        return None

    def mount_at(self, target: str) -> Mount | None:
        for mounts in self.sdks.values():
            for m in mounts:
                if m.target == target:
                    return m
        return None


@dataclass(frozen=True)
class Connection:
    """A line of `workshop connections`: a plug, and the slot it's
    connected to ("" if it isn't), as WORKSHOP/SDK:NAME."""

    interface: str
    plug: str
    slot: str
    notes: str = ""

    @property
    def connected(self) -> bool:
        return bool(self.plug and self.slot)


def parse_connections(text: str) -> list[Connection]:
    """Parse `workshop connections --no-headers WORKSHOP` output: columns
    INTERFACE PLUG SLOT NOTES, none of which can contain spaces, with "-" for
    nothing."""
    result = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[:3] == ["INTERFACE", "PLUG", "SLOT"]:
            continue
        interface, plug, slot = (_scalar(f) for f in fields[:3])
        notes = _scalar(fields[3]) if len(fields) > 3 else ""
        result.append(Connection(interface, plug, slot, notes))
    return result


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
    definitions: Path | None = None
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
            elif key == "definitions":
                definitions = _host_path(_scalar(value))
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
    return Info(project=project, sdks=sdks, definitions=definitions)


Runner = Callable[..., subprocess.CompletedProcess]


def _say(message: str) -> None:
    print(message, file=sys.stderr)


@dataclass
class Workshop:
    """A workshop of the project containing `cwd`, driven through the CLI."""

    name: str
    cwd: Path
    runner: Runner = subprocess.run
    binary: str = field(
        default_factory=lambda: os.environ.get(WORKSHOP_ENV, "workshop")
    )
    # Where aiab's messages, and the echo of each change, go.
    say: Callable[[str], None] = _say
    # Capture the output of changes (for the monitor, which owns the
    # terminal) rather than letting it through.
    quiet: bool = False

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
        self.say(f"+ {shlex.join(cmd)}")
        try:
            if self.quiet:
                self.runner(
                    cmd, cwd=self.cwd, check=True, text=True, capture_output=True
                )
            else:
                self.runner(cmd, cwd=self.cwd, check=True)
        except subprocess.CalledProcessError as e:
            detail = f": {e.stderr.strip()}" if self.quiet and e.stderr else ""
            raise WorkshopError(f"{shlex.join(cmd)} failed{detail}")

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

    def refresh_in_place(self) -> None:
        self._change("refresh", "--in-place", self.name)

    def refresh(self) -> None:
        """Apply the definition, rebuilding the workshop if need be."""
        self._change("refresh", self.name)

    def connections(self) -> list[Connection]:
        """The workshop's plugs (connected or not) and their connections."""
        return parse_connections(self._query("connections", "--no-headers", self.name))

    def connect(self, plug: str, slot: str = "") -> None:
        """Connect plug (WORKSHOP/SDK:PLUG) to slot, a system slot if it's
        just ":NAME"; by default, to the system slot with the plug's
        interface (which fails if there are several)."""
        self._change("connect", plug, slot or f"{self.name}/system")

    def disconnect(self, plug: str, slot: str = "") -> None:
        self._change("disconnect", plug, *([slot] if slot else []))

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


def starter_definition(
    name: str,
    base: str,
    sdk: AgentSdk,
    git_hooks: bool,
    mounts: list[state.Mount] | None = None,
) -> str:
    """The definition aiab writes for a workshop it creates on demand.

    aiab writes it once; from then on it's the user's, like one written by
    `workshop init`.
    """
    lines = [
        "# Created by `aiab run --workshop`. It's yours to edit: run",
        f"# `workshop refresh {name}` to apply changes. `aiab mount` adds plugs here.",
        f"name: {name}",
        f"base: ubuntu@{base}",
        "sdks:",
    ]
    if sdk.secret_slot:
        lines += [
            f"  # Where {sdk.sdk}:{sdk.secret_plug} finds the agent's login: the",
            "  # host keyring item with these attributes. aiab connects the plug",
            "  # to it when it creates the workshop; `workshop disconnect` stops that.",
            "  - name: system",
            "    slots:",
            f"      {sdk.secret_slot}:",
            "        interface: secret",
            "        collection: default",
            "        attributes:",
            *[f"          {k}: {v}" for k, v in sdk.keyring],
        ]
    lines.append(f"  - name: {sdk.sdk}")
    if git_hooks or mounts:
        lines.append("    plugs:")
    if git_hooks:
        lines += [
            "      # For aiab's git guard: aiab points this at its own copy of",
            "      # .git/hooks, so hooks installed in the workshop don't run on",
            "      # the host. Leave it out to share the hooks directory.",
            "      git-hooks:",
            "        interface: mount",
            f"        workshop-target: {GIT_HOOKS_TARGET}",
        ]
    for m in mounts or []:
        lines += [
            f"      {mount_plug_name(m['source'])}:  # aiab mount {m['source']}",
            "        interface: mount",
            f"        workshop-target: {json.dumps(mount_target(m['source']))}",
            f"        read-only: {'true' if m['readonly'] else 'false'}",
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
    mounts = state.get_mounts(ws.cwd)
    path.write_text(starter_definition(ws.name, base, sdk, git_hooks, mounts))
    ws.say(
        f"Created the definition of workshop {ws.name!r} in {path}\n"
        f"(outside {ws.cwd}, so nothing is added to it). It's yours to edit; "
        f"run `workshop refresh {ws.name}` after changing it."
    )
    # --definitions registers the project with its definitions in defs, so
    # every later command finds them on its own.
    ws.launch(definitions=defs)
    if sdk.secret_plug and sdk.secret_slot:
        # Workshop never connects a secret plug by itself: that's for the
        # user, which here is asking aiab to set the workshop up.
        try:
            ws.connect(secret_plug(ws, sdk), f":{sdk.secret_slot}")
        except WorkshopError as e:
            ws.say(f"Warning: {e}")


def secret_plug(ws: Workshop, sdk: AgentSdk) -> str:
    return f"{ws.name}/{sdk.sdk}:{sdk.secret_plug}"


def keyring_has(attributes: tuple[tuple[str, str], ...]) -> bool | None:
    """Whether the host keyring has an item with these attributes, or None
    if that can't be checked (no secret-tool). The value goes nowhere."""
    try:
        r = subprocess.run(
            ["secret-tool", "lookup", *[a for pair in attributes for a in pair]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    return r.returncode == 0


def check_login(ws: Workshop, sdk: AgentSdk) -> None:
    """Say what's missing for the agent to get its login from the host
    keyring: the slot, the connection, or the keyring item. aiab connects
    the plug only when it creates the workshop, so a plug the user
    disconnected stays that way."""
    if not sdk.secret_plug or not sdk.secret_slot:
        return
    plug = secret_plug(ws, sdk)
    slot = f"{ws.name}/system:{sdk.secret_slot}"
    connections = ws.connections()
    mine = [c for c in connections if c.plug == plug]
    if not mine:
        ws.say(
            f"Note: the {sdk.sdk} SDK has no {sdk.secret_plug!r} secret plug, "
            f"so the agent logs in inside the workshop."
        )
        return
    if not any(c.connected for c in mine):
        if any(c.slot == slot for c in connections):
            how = f"`workshop connect {plug} :{sdk.secret_slot}`"
        else:
            attributes = "".join(f"\n          {k}: {v}" for k, v in sdk.keyring)
            how = (
                f"a secret slot for it on the system entry of the definition:"
                f"\n\n  - name: system\n    slots:\n      {sdk.secret_slot}:"
                f"\n        interface: secret\n        collection: default"
                f"\n        attributes:{attributes}\n\n"
                f"`workshop refresh {ws.name}`, and "
                f"`workshop connect {plug} :{sdk.secret_slot}`"
            )
        ws.say(
            f"Note: {plug} isn't connected, so the agent doesn't get its login "
            f"from the host keyring. To have it do that, add {how}."
        )
        return
    if not any(c.slot == slot for c in mine):
        return  # connected to a slot of the user's; its lookup is theirs
    found = keyring_has(sdk.keyring)
    if found:
        return
    lookup = " ".join(f"{k} {v}" for k, v in sdk.keyring)
    if found is None:
        ws.say(
            f"Note: couldn't check the host keyring for the agent's login "
            f"(`secret-tool lookup {lookup}`); install libsecret-tools."
        )
        return
    ws.say(
        f"Note: the host keyring has no login for {plug} yet, so the agent "
        f"will ask you to log in, and keep that login in the workshop. To "
        f"put one in the keyring, make it with\n\n"
        f"  workshop exec {ws.name} -- {sdk.login_command}\n\n"
        f"and store it (secret-tool asks for it) with\n\n"
        f"  secret-tool store --label='{sdk.sdk} login' --collection=default "
        f"{lookup}\n"
    )


# How often to look again at a workshop that's busy with a change.
_SETTLE_INTERVAL = 2.0


def settle(ws: Workshop, status: str | None) -> str | None:
    """Wait out a change in progress (a refresh, say, from the monitor or
    another terminal), and fail clearly on a workshop that needs the user;
    return the status it settles at.

    Workshop calls a workshop "Pending" while a change runs on it, and
    "Waiting" when one has paused on an error (`refresh --wait-on-error`),
    which only the user can resolve; in "Error" a change failed.
    """
    if status == "Pending":
        ws.say(
            f"Workshop {ws.name!r} is busy with a change (see `workshop "
            f"changes`); waiting for it to finish. Ctrl-C to stop waiting."
        )
        while status == "Pending":
            time.sleep(_SETTLE_INTERVAL)
            status = ws.status()
        ws.say(f"Workshop {ws.name!r} is {status} now.")
    if status == "Waiting":
        raise WorkshopError(
            f"workshop {ws.name!r} is waiting: a change on it paused on an error. "
            f"See `workshop changes` and `workshop tasks`, then finish it with "
            f"`workshop refresh --continue {ws.name}` or `--abort`."
        )
    if status == "Error":
        raise WorkshopError(
            f"workshop {ws.name!r} is in error; see `workshop info {ws.name}` and "
            f"`workshop changes`."
        )
    return status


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
    status = settle(ws, status)
    if status == "Off":
        ws.launch()
        status = settle(ws, ws.status())
    if status == "Stopped":
        ws.start()
    elif status != "Ready":
        raise WorkshopError(
            f"workshop {ws.name!r} is {status!r}, which aiab doesn't know how to "
            f"run an agent in; see `workshop info {ws.name}`."
        )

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
    ws: Workshop, info: Info, sdk: AgentSdk, git_guard: bool
) -> list[tuple[Mount, Path]]:
    """The mount plugs aiab points at host directories, and where.

    Not the agent's config: that stays the workshop's own, and the login
    comes from the host keyring (see check_login).
    """
    result: list[tuple[Mount, Path]] = []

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

    for m in state.get_mounts(info.project):
        source = Path(m["source"])
        mount = info.plug_mount(mount_plug_name(source))
        if mount is None:
            ws.say(
                f"Note: {source} is recorded as a mount here but isn't in "
                f"workshop {ws.name!r}; `aiab mount --workshop {ws.name} {source}` "
                f"adds it."
            )
        elif not source.is_dir():
            ws.say(f"Warning: mount {source} not found; skipping")
        else:
            result.append((mount, source))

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


# -- the workshops aiab runs agents in, per directory --


def _workshops_path(directory: Path) -> Path:
    return state.dir_state_dir(directory) / "workshops"


def remembered_workshops(directory: Path) -> list[str]:
    """The workshops `aiab run --workshop` has run agents in for a directory,
    which `aiab mount` and the monitor apply mounts to."""
    try:
        return _workshops_path(directory).read_text().split()
    except FileNotFoundError:
        return []


def remember_workshop(directory: Path, name: str) -> None:
    names = remembered_workshops(directory)
    if name not in names:
        _workshops_path(directory).write_text("".join(f"{n}\n" for n in names + [name]))


# -- mounts --


def mount_plug_name(source: state.StrPath) -> str:
    """The plug for a mounted host directory: readable, and unique per path.

    Plug names are lowercase letters, digits and single hyphens, starting
    with a letter.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", Path(source).name.lower()).strip("-")[:24]
    digest = hashlib.sha256(str(source).encode()).hexdigest()[:6]
    return "-".join(p for p in ("work", slug.strip("-"), digest) if p)


def mount_target(source: state.StrPath) -> str:
    """Where a mounted host directory appears in the workshop, as in aiab's
    own containers."""
    return f"{WORK_PREFIX}/{Path(source).name}"


def definition_path(ws: Workshop, info: Info | None) -> Path:
    """The file holding the workshop's definition."""
    dirs = []
    if info is not None:
        dirs.append(info.definitions or info.project)
    dirs += [definitions_dir(ws.cwd), ws.cwd]
    for d in dirs:
        for candidate in (
            d / ".workshop" / f"{ws.name}.yaml",
            d / "workshop.yaml",
            d / ".workshop.yaml",
        ):
            if candidate.is_file():
                return candidate
    raise WorkshopError(f"couldn't find the definition of workshop {ws.name!r}")


def _round_trip(path: Path) -> tuple[Any, Any]:
    """Load a definition for editing, keeping its comments and layout."""
    try:
        from ruamel.yaml import YAML
        from ruamel.yaml.util import load_yaml_guess_indent
    except ImportError:
        raise WorkshopError(
            "editing workshop definitions needs ruamel.yaml "
            "(apt install python3-ruamel.yaml)"
        )
    text = path.read_text()
    # The guess is of the sequence indent ("  - name" is 4, with the dash
    # offset by 2); mappings are assumed to indent by what's left.
    _, sequence, offset = load_yaml_guess_indent(text)
    if sequence is None or offset is None:
        sequence, offset = 4, 2
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=max(sequence - offset, 2), sequence=sequence, offset=offset)
    return yaml, yaml.load(text)


def _dump(yaml: Any, data: Any) -> str:
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue()


def _plug_host(data: Any, name: str) -> Any:
    """The SDK entry aiab grafts mount plugs onto.

    Mount plugs can only belong to regular SDKs (not the system SDK), so this
    is the agent's SDK, or failing that the first regular SDK.
    """
    from ruamel.yaml.comments import CommentedMap

    entries = [e for e in data.get("sdks") or [] if isinstance(e, CommentedMap)]
    agents = {a.sdk for a in AGENT_SDKS.values()}
    for entry in entries:
        if entry.get("name") in agents:
            return entry
    for entry in entries:
        if entry.get("name") not in ("system", "sketch"):
            return entry
    raise WorkshopError(
        f"workshop {name!r} has no SDK that mount plugs can be added to"
    )


def _set_mount_plugs(
    data: Any, name: str, sources: list[Path], readonly: bool
) -> tuple[list[str], list[str]]:
    """Add or update the mount plugs for sources; return (added, changed)."""
    from ruamel.yaml.comments import CommentedMap

    added, changed = [], []
    for source in sources:
        plug = mount_plug_name(source)
        existing = None
        for entry in data.get("sdks") or []:
            plugs = entry.get("plugs") if isinstance(entry, CommentedMap) else None
            if plugs and plug in plugs:
                existing = plugs[plug]
        if existing is not None:
            if bool(existing.get("read-only", False)) != readonly:
                existing["read-only"] = readonly
                changed.append(plug)
            continue
        host = _plug_host(data, name)
        if host.get("plugs") is None:
            host["plugs"] = CommentedMap()
        attrs = CommentedMap()
        attrs["interface"] = "mount"
        attrs["workshop-target"] = mount_target(source)
        attrs["read-only"] = readonly
        host["plugs"][plug] = attrs
        host["plugs"].yaml_add_eol_comment(f"aiab mount {source}", plug)
        added.append(plug)
    return added, changed


def _remove_mount_plugs(data: Any, sources: list[Path]) -> list[str]:
    from ruamel.yaml.comments import CommentedMap

    removed = []
    for source in sources:
        plug = mount_plug_name(source)
        for entry in data.get("sdks") or []:
            plugs = entry.get("plugs") if isinstance(entry, CommentedMap) else None
            if plugs and plug in plugs:
                del plugs[plug]
                if not plugs:
                    del entry["plugs"]
                removed.append(plug)
    return removed


def _rebuild_note(ws: Workshop, path: Path) -> str:
    return (
        f"Changed {path}. That needs the workshop rebuilt, which discards "
        f"changes made in it since it was last launched or refreshed, so it "
        f"isn't applied yet: run `workshop refresh {ws.name}` when that's OK."
    )


def add_mounts(ws: Workshop, sources: list[Path], readonly: bool) -> None:
    """Mount host directories in a running workshop, by adding mount plugs
    to its definition, applying them in place and pointing them at sources.

    Changing the mode of a mount that's already there needs a rebuild, so
    that's only written to the definition, for the user to apply.
    """
    status = ws.status()
    if status is None:
        raise WorkshopError(f"this project has no workshop {ws.name!r}")
    if status == "Off":
        # Not launched: the definition is all there is, and launching it
        # applies the plugs (`aiab run` then points them at the sources).
        path = definition_path(ws, None)
        yaml, data = _round_trip(path)
        added, changed = _set_mount_plugs(data, ws.name, sources, readonly)
        if added or changed:
            path.write_text(_dump(yaml, data))
            ws.say(f"Changed {path}; it applies when the workshop is launched.")
        return
    if status != "Ready":
        ws.start()
    info = ws.info()
    path = definition_path(ws, info)
    original = path.read_text()
    yaml, data = _round_trip(path)
    added, changed = _set_mount_plugs(data, ws.name, sources, readonly)
    if added or changed:
        path.write_text(_dump(yaml, data))
    if changed:
        ws.say(_rebuild_note(ws, path))
        return
    if added:
        ws.say(f"Added {', '.join(added)} to {path}")
        try:
            ws.refresh_in_place()
        except WorkshopError as e:
            path.write_text(original)
            raise WorkshopError(
                f"{e}\nThe definition probably has other changes that need a "
                f"rebuild; {path} is back as it was. Apply those with "
                f"`workshop refresh {ws.name}`, then mount again."
            )
        info = ws.info()
    wanted = []
    for source in sources:
        mount = info.plug_mount(mount_plug_name(source))
        if mount is None:
            raise WorkshopError(
                f"plug {mount_plug_name(source)} isn't in workshop {ws.name!r}"
            )
        wanted.append((mount, source))
    adopt_all(ws, wanted)


def remove_mounts(ws: Workshop, sources: list[Path]) -> None:
    """Take mount plugs out of the definition, for the user to apply."""
    try:
        info: Info | None = ws.info()
    except WorkshopError:
        info = None
    path = definition_path(ws, info)
    yaml, data = _round_trip(path)
    if _remove_mount_plugs(data, sources):
        path.write_text(_dump(yaml, data))
        ws.say(_rebuild_note(ws, path))


# -- the monitor's Workshop tab --


@dataclass(frozen=True)
class SdkEntry:
    """An SDK of a workshop: in its definition, installed, or both (when
    they differ, the definition hasn't been applied)."""

    name: str
    channel: str = ""
    in_definition: bool = True
    installed: bool = True


def sdk_entries(defined: list[tuple[str, str]], info: Info | None) -> list[SdkEntry]:
    """The SDKs in the definition, (name, channel) in its order, then any
    installed SDKs it no longer has. The system SDK is always installed;
    it's listed only when the definition has an entry for it."""
    installed = set(info.sdks) if info is not None else set()
    names = {name for name, _ in defined}
    entries = [
        SdkEntry(name, channel, in_definition=True, installed=name in installed)
        for name, channel in defined
    ]
    entries += [
        SdkEntry(name, in_definition=False, installed=True)
        for name in sorted(installed - names)
        if name != "system"
    ]
    return entries


def defined_sdks(path: Path) -> list[tuple[str, str]]:
    """(name, channel) of each SDK entry in a definition."""
    _, data = _round_trip(path)
    result = []
    for entry in data.get("sdks") or []:
        if isinstance(entry, dict) and entry.get("name"):
            result.append((str(entry["name"]), str(entry.get("channel") or "")))
    return result


def add_sdk(ws: Workshop, path: Path, name: str, channel: str = "") -> None:
    """Add an SDK entry to the definition, for the user to apply (an SDK
    can't be added in place)."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    yaml, data = _round_trip(path)
    sdks = data.get("sdks")
    if sdks is None:
        sdks = data["sdks"] = CommentedSeq()
    if any(isinstance(e, dict) and e.get("name") == name for e in sdks):
        raise WorkshopError(f"workshop {ws.name!r} already has SDK {name!r}")
    entry = CommentedMap()
    entry["name"] = name
    if channel:
        entry["channel"] = channel
    sdks.append(entry)
    path.write_text(_dump(yaml, data))
    ws.say(f"Added SDK {name} to {path}; Rebuild installs it.")


def remove_sdk(ws: Workshop, path: Path, name: str) -> None:
    """Take an SDK entry, and its plugs, out of the definition, for the user
    to apply."""
    yaml, data = _round_trip(path)
    sdks = data.get("sdks") or []
    for i, entry in enumerate(sdks):
        if isinstance(entry, dict) and entry.get("name") == name:
            del sdks[i]
            break
    else:
        raise WorkshopError(f"{path} has no SDK {name!r}")
    if not sdks:
        del data["sdks"]
    path.write_text(_dump(yaml, data))
    ws.say(f"Removed SDK {name} from {path}; Rebuild removes it.")


def _keeping_sources(ws: Workshop, apply: Callable[[], None]) -> None:
    """Apply the definition, then point every mount plug that survived at
    the host directory it had before, should applying have reset it.

    Definitions don't hold host directories (see `workshop remount`), so
    those are only in the workshop: the ones aiab adopted (agent config,
    git hooks, `aiab mount`) and any the user did by hand.
    """
    before = {
        (m.sdk, m.plug): m.host_source
        for mounts in ws.info().sdks.values()
        for m in mounts
    }
    apply()
    wanted = []
    for mounts in ws.info().sdks.values():
        for m in mounts:
            source = before.get((m.sdk, m.plug))
            if source is not None and source != m.host_source and source.is_dir():
                wanted.append((m, source))
    adopt_all(ws, wanted)


def apply_in_place(ws: Workshop) -> None:
    """Apply the definition without a rebuild, or fail saying it needs one."""
    _keeping_sources(ws, ws.refresh_in_place)


def rebuild(ws: Workshop) -> None:
    """Apply the definition, rebuilding the workshop if need be."""
    _keeping_sources(ws, ws.refresh)
