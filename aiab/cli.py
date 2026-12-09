# Copyright (C) 2026 Canonical Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# aiab.cli - the `aiab` command-line front end.
#
# A Click group with a command per verb (run, stop, remove, mv, forget, mount,
# unmount, net, upgrade, list, gc, lxc). The LXD engine
# (Lxd/Container) lives in aiab.lxd, provisioning in aiab.provision, the
# per-agent data in aiab.agents, and the filtering-proxy/idle-stop plumbing in
# aiab.lifecycle; this module just parses arguments and orchestrates. The Lxd
# connection is built once per invocation and passed to commands via ctx.obj.

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

import click

from . import (
    PROJECT,
    CONTAINER_USER,
    CONTAINER_LOGIN,
    CONTAINER_HOME,
    WORK_PREFIX,
    STATE_MOUNT,
)
from . import agents
from . import attention
from . import bridge
from . import focus
from . import lifecycle
from . import lxd
from . import netproxy
from . import profiles
from . import provision
from . import release
from . import shellwin
from . import state
from . import transcripts
from . import workshop

CONFIG_CONTAINER_PATH: str = CONTAINER_HOME  # agent home dir is mounted here

# PATH for the agent process (and so everything it spawns). Without this, lxc
# exec falls back to a default that lacks ~/.local/bin — where the agent
# installers (and tools a setup script installs) put their binaries. Login
# shells reset PATH in /etc/profile and get ~/.local/bin back from the
# /etc/profile.d snippet provisioned into the template (see aiab.provision).
_CONTAINER_PATH: str = (
    f"{CONTAINER_HOME}/.local/bin:"
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)

AGENT_CHOICE = click.Choice(agents.AGENT_NAMES)

# The type for every directory-valued parameter. Its only real job is shell
# completion: click derives the completion script from the command tree, and
# this is what makes a DIR parameter offer directories (see docs/install.md).
# Deliberately no exists=True — `aiab remove --for` and `aiab unmount` are
# expected to work on a directory that has already been deleted, to clean up
# the container and records it left behind. A path that exists but is a file
# is still rejected, which is what the old hand-written completions could only
# hint at.
_DIR = click.Path(file_okay=False)


def _agent_command(
    cfg: agents.Agent, agent_args: tuple[str, ...], shell: bool
) -> list[str]:
    """Build the command run interactively inside the session container."""
    if shell:
        # bash doesn't take the agent's arguments; silently dropping them
        # would be confusing (`aiab run --shell claude -- -c 'echo hi'` would
        # just open a shell with no explanation), so reject the combination.
        if agent_args:
            raise click.UsageError("--shell doesn't take agent arguments")
        return ["bash", "-l"]
    cmd_args = list(cfg.extra_args) + list(agent_args)
    return [cfg.command] + cmd_args


def _realdir(path: str | None) -> Path:
    return Path(path).resolve() if path else Path.cwd()


# -- git guard --
#
# Git hooks and several .git/config keys (core.hooksPath, aliases, core.pager,
# core.fsmonitor, filter clean/smudge, ...) are code that runs when *host* git
# touches the repo — i.e. outside the container, on commands as innocuous as
# `git status` or `git diff`. The agent works in the mounted, writable working
# tree, so without protection it could drop such a payload into .git and have
# it fire on the host. The git guard gives the container its own copies of
# .git/hooks (read-write, so in-container hook installs still work — they just
# stay in the container) and .git/config (read-only), seeded from the host's,
# bind-mounted over the repo's real paths. The host's files are shadowed and
# left untouched.
#
# Like the rest of the sandbox this guards against an agent wandering, not
# against a deliberate exploit. The shadows are bind mounts layered over the
# real .git, which lives inside the mounted work dir, so container root can
# `sudo umount` one and get the host's path back read-write. No kernel bug
# needed; it just takes deliberately reaching for it. What the kernel does
# rule out is the unprivileged version: mounts inherited through a user
# namespace are locked together, so umount fails with EINVAL for anyone who
# isn't root in the container. Known, accepted, and explained in
# docs/concepts.md ("the git guard") along with why the fixes are worse.


def _reseed_file(dst: Path, src: Path) -> None:
    """Copy src onto dst in place, preserving dst's inode if it already exists.

    In place (a truncating write, not an atomic rename) so that a sidecar
    already bind-mounted into a reused, running container reflects the new
    contents — a rename would leave the live mount pointing at the old inode.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _reseed_tree(dst: Path, src: Path) -> None:
    """Refresh dst to mirror src's entries, clearing dst's in place.

    The directory itself is preserved (only its entries are replaced), so a
    live bind mount of it keeps working in a reused container.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for child in dst.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in src.iterdir():
        target = dst / child.name
        if child.is_dir() and not child.is_symlink():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)


def _guard_git_repo(
    session: lxd.Container, repo_dir: Path, container_path: str, guard: Path
) -> None:
    """Shadow repo_dir's .git/hooks and .git/config with sidecars under guard.

    repo_dir is a host repo whose .git lives at {container_path}/.git inside the
    container; guard is the host dir holding the per-repo sidecar copies. No-op
    when repo_dir is not a git repository, or when its .git is a gitfile rather
    than a directory (e.g. a linked worktree or submodule checkout mounted
    directly) — there the .git/hooks and .git/config paths don't live where we'd
    mount them, so we skip rather than guard the wrong thing.
    """
    git_dir = repo_dir / ".git"
    if not git_dir.is_dir():
        return

    host_hooks = git_dir / "hooks"
    if host_hooks.is_dir():
        side_hooks = guard / "hooks"
        _reseed_tree(side_hooks, host_hooks)
        session.add_config_overlay(
            side_hooks,
            f"{container_path}/.git/hooks",
            container_user=CONTAINER_USER,
        )

    host_config = git_dir / "config"
    if host_config.is_file():
        side_config = guard / "config"
        _reseed_file(side_config, host_config)
        session.add_config_overlay(
            side_config,
            f"{container_path}/.git/config",
            container_user=CONTAINER_USER,
            readonly=True,
        )


def _setup_git_guard(
    session: lxd.Container, work_dir: Path, container_cwd: str
) -> None:
    """Shadow the work dir repo's .git/hooks and .git/config (see git guard)."""
    _guard_git_repo(session, work_dir, container_cwd, state.git_guard_dir(work_dir))


def _guard_mount(
    container: lxd.Container, for_dir: Path, source: Path, container_path: str
) -> None:
    """Git-guard a read-write mounted repo so the agent can't plant hooks or
    config that fire on the host. Sidecars live in a per-mount subdir of
    for_dir's guard dir, keyed by the mount source so mounts don't collide.
    """
    _guard_git_repo(
        container, source, container_path, state.git_guard_dir(for_dir, source)
    )


# -- tmux control plane --
#
# `aiab run` on a terminal gets wrapped in tmux: the agent in the main pane,
# `aiab monitor` (the host-side control plane, see aiab.netwatch /
# aiab.monitor_tui) in a small pane below it. Two layers, both thin:
#
#  * outside tmux, run() execs `tmux new-session` re-running the very same
#    aiab command line — the re-run sees TMUX set, so the recursion ends;
#  * inside tmux (whether our own session or one the user already had),
#    _monitor_pane() splits off the monitor pane for the duration of the
#    agent session and kills it afterwards.
#
# The session is named after the container (_tmux_group), so a second run for
# the same directory can find the first instead of starting an unrelated
# session. It joins as a tmux *session group*: one shared window list, one
# window per agent, but a per-session current-window pointer, so each terminal
# sees every agent for the directory and can look at whichever it likes
# without dragging anyone else's view along.
#
# The monitor's presence is also what switches the proxy from fail-fast 403s
# to parking unknown hosts for an interactive decision.

# When run() re-execs under its own tmux session, it exports this env var
# pointing at a temp file. If the agent exits into a background session (see
# _notify_backgrounded), the inner process writes its notice there so the
# outer process can reprint it in the *persistent* terminal after tmux closes
# -- otherwise the notice would vanish with the tmux pane.
_EXIT_NOTICE_ENV = "AIAB_EXIT_NOTICE_FILE"


def _self_argv0() -> str:
    """An absolute path for re-invoking aiab (sys.argv[0] may be a bare name)."""
    argv0 = sys.argv[0]
    if os.sep in argv0:
        return str(Path(argv0).resolve())
    return shutil.which(argv0) or argv0


# What every aiab session-group name starts with, so one can be recognised as
# ours and the container it is for read back out of it (see _shell_identity).
_TMUX_GROUP_PREFIX = "aiab-"


def _tmux_usable() -> bool:
    """Whether a session can be put in a tmux window at all.

    Both halves matter: without tmux installed there is nothing to wrap a
    session in, and without a terminal there is nobody to attach — a piped or
    redirected `aiab run` has to stay the process it already is.
    """
    return sys.stdin.isatty() and shutil.which("tmux") is not None


def _tmux_group(container_name: str) -> str:
    """The tmux session-group name for a session container.

    Keyed by the container, which is exactly the granularity that shares a
    working tree: two runs that land in the same container belong in one group,
    and a different agent or isolated profile (a different container) gets its
    own.
    """
    return f"{_TMUX_GROUP_PREFIX}{container_name}"


def _tmux_sessions() -> list[tuple[str, str]]:
    """Every live tmux session as (name, group); empty if there is no server.

    A lone session reports an empty group, so a group's members are the
    sessions whose group matches *or* the session named after the group
    itself — see _tmux_group_member.
    """
    r = subprocess.run(
        ["tmux", "list-sessions", "-F", "#{session_name}\t#{session_group}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return []  # no server running yet, so no sessions
    out = []
    for line in r.stdout.splitlines():
        name, _, group = line.partition("\t")
        if name:
            out.append((name, group))
    return out


def _tmux_group_member(group: str, sessions: list[tuple[str, str]]) -> str | None:
    """Name a live session of `group` to attach a new one to, or None.

    Any member will do: joining via a member's name puts the new session in
    that member's group, so the group outlives the session that started it
    (the first run can exit while later ones keep the group alive under
    generated names).
    """
    for name, member_group in sessions:
        if member_group == group or (not member_group and name == group):
            return name
    return None


def _tmux_session_name(group: str, taken: set[str]) -> str:
    """The group name itself if free, else the first free '<group>-N'."""
    if group not in taken:
        return group
    n = 2
    while f"{group}-{n}" in taken:
        n += 1
    return f"{group}-{n}"


def _tmux_window_commands(session: str) -> list[str] | None:
    """The start command of every window in `session`, or None if unknown.

    Used to tell whether a `new-session -t` actually joined anything: tmux
    does *not* fail when the target has exited since we looked it up. It
    quietly creates a fresh group with a default shell window instead, which
    reports an empty start command — every window aiab makes runs an explicit
    wrapper script, so "no start command" means tmux invented it.

    Deliberately not decided by "our session has no group siblings": the member
    we joined can exit a moment later, which looks identical from the group's
    side but leaves us legitimately holding *its* agent window. Testing the
    window itself can't confuse the two, and never risks killing a live agent.
    """
    r = subprocess.run(
        ["tmux", "list-windows", "-t", session, "-F", "#{pane_start_command}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    return r.stdout.splitlines()


def _tmux_joined_nothing(commands: list[str] | None) -> bool:
    """True when a `new-session -t` shared no windows with anyone.

    `commands` is _tmux_window_commands() for the session just created: all
    empty means every window in it is one tmux made for us, so the target was
    already gone. Neither None (the query failed) nor an empty list (a session
    always has at least one window, so this means we cannot see it) is that
    case — leave the session alone rather than discard one we can't read.
    """
    if not commands:
        return False
    return not any(commands)


def _reexec_under_tmux(
    group: str,
    window: str,
    inner_argv: list[str] | None = None,
    mark: tuple[str, str] | None = None,
) -> None:
    """Run this aiab invocation inside a tmux session named for its container.

    The first run for a container creates the session; a concurrent one joins
    it as a *grouped* session, which shares the window list but keeps its own
    current-window pointer — so each terminal sees every agent running for the
    directory and can look at whichever it likes without moving anyone else's
    view.

    `inner_argv` is what the window should run, for a caller whose window is
    not simply this command again: `aiab shell` hands over its terminal to the
    same `aiab run --shell` a shell window runs under tmux (see
    aiab.shellwin), and re-running `aiab shell` there would only look for a
    window to switch to all over again. `mark` is a tmux pane option to set on
    the pane, which is how a shell says which container it is in (the pane
    rather than the window because a shell can be moved between them — see
    aiab.shellwin).

    Stderr from the inner process is teed to a temp file while still showing
    live in the pane.  After tmux closes, if the inner exit code was non-zero
    and the log has content, the log is printed to the outer terminal so that
    errors do not disappear with the pane.

    Mouse mode is set on our session only (no -g, so a user's own tmux
    sessions and config are untouched): clicks then switch pane focus, and
    reach the watch pane's allow/deny buttons even while the agent pane has
    focus. Focus reporting, which has no scope narrower than the server, is
    turned on just before the terminal attaches — the only moment it can be
    (see aiab.focus).
    """
    inner = shlex.join(inner_argv or [_self_argv0(), *sys.argv[1:]])

    # Pre-create the log, rc, and notice files so we know the paths before
    # launching. The notice file carries a message (e.g. "backgrounded") from
    # the inner process out to the persistent terminal (see _EXIT_NOTICE_ENV).
    log_fd, log_path = tempfile.mkstemp(prefix="aiab-stderr-", suffix=".log")
    os.close(log_fd)
    rc_fd, rc_path = tempfile.mkstemp(prefix="aiab-rc-", suffix=".txt")
    os.close(rc_fd)
    notice_fd, notice_path = tempfile.mkstemp(prefix="aiab-notice-", suffix=".txt")
    os.close(notice_fd)

    sessions = _tmux_sessions()
    member = _tmux_group_member(group, sessions)
    name = _tmux_session_name(group, {s for s, _ in sessions})

    # A pane option the caller wants on the pane this runs in, set from inside
    # it, where TMUX_PANE names that pane. That works the same whether tmux
    # makes the window below or in a session we join, and it lands before the
    # container starts — so a second ask for this shell finds this pane rather
    # than opening a duplicate while it is still coming up.
    mark_cmd = ""
    if mark is not None:
        option, value = mark
        mark_cmd = (
            'tmux set-option -p -t "$TMUX_PANE" '
            f"{shlex.quote(option)} {shlex.quote(value)} 2>/dev/null\n"
        )

    # Write a bash wrapper that tees stderr and records the exit code, both to
    # files the outer process can read after tmux exits.
    #
    # It also exports which Workshop to use (see workshop.environment): tmux
    # starts the script with its server's environment, not ours.
    #
    # The trailing kill-session is what returns the terminal. A lone session
    # dies with its only window, but a grouped one shares the *other* runs'
    # windows, so when our agent exits tmux would simply show somebody else's
    # agent and leave this terminal attached. Killing our own session detaches
    # just us; the other members and their agents are untouched. It runs after
    # the exit code is recorded, since it takes this script's pane with it.
    script_fd, script_path = tempfile.mkstemp(prefix="aiab-run-", suffix=".sh")
    try:
        os.write(
            script_fd,
            (
                "#!/bin/bash\n"
                + "".join(
                    f"export {k}={shlex.quote(v)}\n"
                    for k, v in workshop.environment().items()
                )
                + f"export {_EXIT_NOTICE_ENV}={shlex.quote(notice_path)}\n"
                f"{mark_cmd}"
                f"{inner} 2> >(tee {shlex.quote(log_path)} >&2)\n"
                f"echo $? > {shlex.quote(rc_path)}\n"
                f"tmux kill-session -t {shlex.quote(name)} 2>/dev/null\n"
            ).encode(),
        )
    finally:
        os.close(script_fd)
    os.chmod(script_path, 0o700)

    # Ask tmux to have this terminal report focus, before it attaches below.
    # That is the only moment tmux passes the request on (see aiab.focus), and
    # without it the monitor cannot tell whether you are looking at a waiting
    # agent, so it never says one is.
    focus.enable()

    if member is not None:
        # Detached first, so our window exists before this terminal attaches and
        # there is no flicker through somebody else's agent.
        subprocess.run(["tmux", "new-session", "-d", "-t", member, "-s", name])
        if _tmux_joined_nothing(_tmux_window_commands(name)):
            # The member exited between the lookup above and this join, so tmux
            # gave us a fresh group with a default window rather than sharing
            # anything (see _tmux_window_commands). There is nothing to join:
            # discard it and start the group cleanly, which also gets the group
            # name right for the runs after us. Safe to kill — the only window
            # is tmux's own, and ours does not exist yet.
            subprocess.run(
                ["tmux", "kill-session", "-t", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            member = None

    if member is None:
        subprocess.run(
            [
                "tmux",
                "new-session",
                "-s",
                name,
                "-n",
                window,
                "-c",
                os.getcwd(),
                script_path,
                ";",
                "set-option",
                "mouse",
                "on",
            ]
        )
    else:
        subprocess.run(["tmux", "set-option", "-t", name, "mouse", "on"])
        subprocess.run(
            [
                "tmux",
                "new-window",
                "-t",
                name,
                "-n",
                window,
                "-c",
                os.getcwd(),
                script_path,
            ]
        )
        subprocess.run(["tmux", "attach-session", "-t", name])
    # Read the inner process's exit code (tmux does not propagate it).
    inner_rc = 1
    finished = False
    try:
        inner_rc = int(Path(rc_path).read_text().strip())
        finished = True
    except (OSError, ValueError):
        pass
    finally:
        Path(rc_path).unlink(missing_ok=True)

    # Only remove the wrapper once it has actually finished. tmux also returns
    # here when the client *detaches* (C-b d) with the agent still running, and
    # bash may not have read the whole script yet — deleting it then can break
    # a live session. Leaks a small file in that case, which beats that.
    if finished:
        os.unlink(script_path)

    # Display any captured stderr in the outer terminal on unclean exit.
    try:
        stderr_log = Path(log_path).read_text()
        if inner_rc != 0 and stderr_log.strip():
            sys.stderr.write("\n--- stderr from failed aiab session ---\n")
            sys.stderr.write(stderr_log)
            if not stderr_log.endswith("\n"):
                sys.stderr.write("\n")
            sys.stderr.write("---\n")
    finally:
        Path(log_path).unlink(missing_ok=True)

    # Reprint the inner process's exit notice (if any) here, in the persistent
    # terminal, so it survives the tmux pane closing.
    try:
        notice = Path(notice_path).read_text()
        if notice.strip():
            sys.stderr.write(notice)
    finally:
        Path(notice_path).unlink(missing_ok=True)

    sys.exit(inner_rc)


@contextlib.contextmanager
def _monitor_pane(
    work_dir: Path,
    container_name: str | None,
    enabled: bool,
    agent: str | None = None,
    profile_name: str | None = None,
    workshop_name: str | None = None,
) -> Iterator[None]:
    """Show `aiab monitor` in a tmux pane below us for the duration.

    The pane is told which session container it is steering, so its mounts
    view edits that container's live mounts, and which run made it, so its
    Shell button can open a shell in the same container the same way `aiab
    shell` would (see aiab.shellwin). Best-effort: if the split fails (ancient
    tmux, weird layout), the agent session proceeds without a control plane
    and the proxy stays fail-fast.
    """
    pane_id = None
    if enabled:
        # tmux runs the pane with its server's environment, so say which
        # Workshop the Workshop tab should use (see workshop.environment).
        env = [f"{k}={v}" for k, v in workshop.environment().items()]
        monitor_cmd = shlex.join(
            [
                *(["env", *env] if env else []),
                _self_argv0(),
                "monitor",
                f"--for={work_dir}",
                *([f"--container={container_name}"] if container_name else []),
                *([f"--agent={agent}"] if agent else []),
                *([f"--profile={profile_name}"] if profile_name else []),
                *([f"--workshop={workshop_name}"] if workshop_name else []),
            ]
        )
        r = subprocess.run(
            # -d keeps focus on the agent pane; -P -F prints the new pane's
            # id so we can kill exactly that pane (and not whatever else the
            # user has since opened) when the agent exits.
            [
                "tmux",
                "split-window",
                "-d",
                "-l",
                "10",
                "-P",
                "-F",
                "#{pane_id}",
                monitor_cmd,
            ],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            pane_id = r.stdout.strip() or None
        else:
            print(
                f"Warning: could not open monitor pane: {r.stderr.strip()}",
                file=sys.stderr,
            )
    try:
        yield
    finally:
        if pane_id:
            subprocess.run(
                ["tmux", "kill-pane", "-t", pane_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


class _Command(click.Command):
    """A Command that prepares the LXD connection before invoking its body.

    The 'aiab' project is created lazily on first use (see lxd.run), so this
    just builds the connection and stashes it on the context.
    """

    def invoke(self, ctx: click.Context) -> Any:
        conn = lxd.Lxd(PROJECT)
        ctx.obj = conn
        return super().invoke(ctx)


class _Group(click.Group):
    command_class = _Command


@click.group(cls=_Group)
def main() -> None:
    """Run coding agents in disposable per-directory LXD containers."""


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


def _record_runtime_mounts(
    work_dir: Path, add_mount: tuple[str, ...], add_mount_rw: tuple[str, ...]
) -> None:
    """Persist mounts supplied on one `aiab run` for future sessions too."""
    for d in add_mount:
        state.set_mount(work_dir, d, readonly=True)
    for d in add_mount_rw:
        state.set_mount(work_dir, d, readonly=False)


def _home_mounts(entries: list[str], home: Path) -> list[tuple[Path, str]]:
    """Host/container path pairs laying `entries` of `home` onto the container home.

    Both ends of a bind mount have to exist, so an entry `home` doesn't have
    yet is created empty first — a trailing '/' marks a directory, anything
    else a file. That is the fresh-install case; an established home already
    has them.
    """
    mounts: list[tuple[Path, str]] = []
    for entry in entries:
        rel = entry.rstrip("/")
        host_path = home / rel
        if not host_path.exists():
            host_path.parent.mkdir(parents=True, exist_ok=True)
            if entry.endswith("/"):
                host_path.mkdir()
            else:
                host_path.touch()
        mounts.append((host_path, f"{CONTAINER_HOME}/{rel}"))
    return mounts


def _shared_home_mounts(cfg: agents.Agent, shared_home: Path) -> list[tuple[Path, str]]:
    """Host/container path pairs for the parts of the home that stay shared.

    The container's home is the directory's own (state.session_home_dir), so
    these are laid over it from the agent's shared home — the credentials and
    user config you want to set up once rather than once per project.
    """
    return _home_mounts(cfg.shared_paths, shared_home)


def _private_home_mounts(
    cfg: agents.Agent, session_home: Path
) -> list[tuple[Path, str]]:
    """Host/container path pairs for what a shared directory shares too much of.

    Where an agent's config had to be shared a whole directory at a time
    (copilot's ~/.copilot — see agents.Agent.shared_paths), the per-directory
    state inside it is mounted back from the directory's own home on top. So
    these must be applied *after* the shared mounts they sit inside.
    """
    return _home_mounts(cfg.private_paths, session_home)


def _notify_backgrounded(session: lxd.Container, agent: str) -> None:
    """Tell the user their agent kept running in the background after it exited.

    Claude Code's /background exits the foreground process while the session
    keeps running under a daemon in the container, so `aiab run` returns as if
    the session were over. Without this the user is dropped back to their shell
    with no sign of what happened — and under aiab's own tmux, any message
    /background printed vanished with the pane. The idle-stopper keeps the
    container up while the session is live (see aiab.stopper); this makes that
    visible and says how to get back in.

    Printed to stderr (which persists in the no-tmux and user's-own-tmux
    cases) and, when run() re-execs under its own tmux, also handed to the
    outer process via _EXIT_NOTICE_ENV so it survives the pane closing.
    """
    lines = [
        "",
        f"{agent} is still running in the background inside container "
        f"'{session.name}'.",
        "The container will stay up until that session finishes.",
        f"Re-attach from this directory with `aiab shell {agent}`, "
        f"then `{agent} agents`.",
    ]
    notice = "\n".join(lines) + "\n"
    print(notice, file=sys.stderr, end="")

    notice_file = os.environ.get(_EXIT_NOTICE_ENV)
    if notice_file:
        with contextlib.suppress(OSError):
            Path(notice_file).write_text(notice)


def _drop_stale_home_overlays(
    session: lxd.Container, wanted: list[tuple[Path, str]]
) -> None:
    """Remove config overlays nested inside a directory this run mounts whole.

    A container built by an earlier aiab carries the overlays that aiab wanted
    then, and add_config_overlay only ever adds. That is fine while the sets
    only grow, but not when a mount moves *up*: copilot's four shared config
    files became a mount of the whole ~/.copilot (see agents.py), and the
    leftover ~/.copilot/config.json file mount would be layered straight back
    over the new directory mount — reinstating the EBUSY the move was fixing.

    So anything left mounted underneath one of this run's directory mounts in
    the home, and not itself wanted, is removed. Scoped that way rather than
    applied to every cfg-* device, because the git guard adds overlays of its
    own (under /work) later in the run, and the dirstate mount holds files
    that are the directory's to keep.
    """
    keep = {container_path for _host, container_path in wanted}
    roots = [c for h, c in wanted if h.is_dir() and c.startswith(CONTAINER_HOME + "/")]
    for name, container_path in session.config_overlays().items():
        if container_path in keep:
            continue
        if any(container_path.startswith(root + "/") for root in roots):
            session.remove_device(name)
            print(f"Dropped stale overlay container:{container_path}", file=sys.stderr)


def _apply_session_mounts(
    session: lxd.Container,
    cfg: agents.Agent,
    work_dir: Path,
    add_mount: tuple[str, ...],
    add_mount_rw: tuple[str, ...],
    shared_home: Path,
    session_home: Path,
) -> tuple[str, list[tuple[Path, str, bool]]]:
    """Mount the source dir, recorded extras, dirstate, and config overlays."""
    container_cwd = session.add_device(work_dir, work_prefix=WORK_PREFIX)

    _record_runtime_mounts(work_dir, add_mount, add_mount_rw)
    applied_mounts = _apply_recorded_mounts(session, work_dir)

    # Ordered outermost first, because several of these nest: the versioned
    # overlays land inside the shared mounts (opencode's AGENTS.md goes in
    # .config/opencode/) and the private mounts inside them too (copilot's
    # session state goes in .copilot/), and in each case the inner one has to
    # win. Adding them in this order gets that for a running container; a
    # container restarted behind our back is put right by the forced re-add
    # below.
    home_overlays = [
        # The directory's persistent state dir (shared by all agents for this
        # directory). /setup-container maintains the setup script there, so it
        # survives container recreation.
        (state.dir_state_dir(work_dir), STATE_MOUNT),
        # Credentials and user config, laid over the directory's own home.
        *_shared_home_mounts(cfg, shared_home),
        # The per-directory state carved back out of a shared directory.
        *_private_home_mounts(cfg, session_home),
        # The versioned config this repo ships for the agent.
        *[(h, c) for h, c in cfg.overlays if h.exists()],
    ]

    _drop_stale_home_overlays(session, home_overlays)

    # A nested overlay is re-added even when its device is already right, so
    # that it is mounted *after* the mount it sits inside: LXD's own ordering
    # when it starts a container is not something we get to choose, and an
    # inner mount applied first is silently shadowed by the outer one.
    outer = {c for h, c in home_overlays if h.is_dir()}
    for host_path, container_path in home_overlays:
        nested = any(
            container_path.startswith(root + "/")
            for root in outer
            if root != container_path
        )
        session.add_config_overlay(
            host_path, container_path, container_user=CONTAINER_USER, force=nested
        )
    return container_cwd, applied_mounts


def _apply_network_policy(
    conn: lxd.Lxd,
    session: lxd.Container,
    work_dir: Path,
    agent: str,
    profile: str | None = None,
) -> dict[str, str]:
    """Apply the recorded network policy and return proxy env vars."""
    policy = state.get_network(work_dir)
    nic_names = conn.profile_nic_names()
    if policy["mode"] != state.MODE_RESTRICTED:
        session.unmask_profile_devices(nic_names)
        session.remove_device("netproxy")
        return {}

    session.mask_profile_devices(nic_names)
    sock_name = lifecycle.ensure_proxy(session, work_dir, agent, profile)
    session.add_proxy_device(
        "netproxy",
        listen=f"tcp:127.0.0.1:{netproxy.PROXY_PORT}",
        connect=f"unix:{sock_name}",
    )
    proxy_url = f"http://127.0.0.1:{netproxy.PROXY_PORT}"
    env = {
        var: proxy_url
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
    }
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1"
    print(
        "Network is restricted; use 'aiab net' to inspect or adjust.",
        file=sys.stderr,
    )
    return env


def _apply_git_guard(
    session: lxd.Container,
    work_dir: Path,
    container_cwd: str,
    applied_mounts: list[tuple[Path, str, bool]],
) -> None:
    """Shadow host-facing git config/hooks for writable mounted repos."""
    _setup_git_guard(session, work_dir, container_cwd)
    for source, mount_cwd, readonly in applied_mounts:
        if not readonly:
            _guard_mount(session, work_dir, source, mount_cwd)


# The container user's systemd user manager, which a normal login would have
# started. `lxc exec` goes nowhere near PAM, so logind never hears of the agent
# and nothing starts one: no `systemctl --user`, no session bus, no
# /run/user/<uid>. Lingering is the part that doesn't need a login — logind
# starts a lingering user's manager at boot — and the marker is just a file,
# so it is written directly rather than by asking a logind that may still be
# coming up in a container that has only just started. Starting the unit as
# well covers the run that writes it, and waits for the manager to be up, so
# the bus is there by the time the agent looks; once it is running that is a
# no-op of a few milliseconds.
_RUNTIME_DIR = f"/run/user/{CONTAINER_USER}"
_USER_ENV = {
    "XDG_RUNTIME_DIR": _RUNTIME_DIR,
    "DBUS_SESSION_BUS_ADDRESS": f"unix:path={_RUNTIME_DIR}/bus",
}
_START_USER_MANAGER = (
    "mkdir -p /var/lib/systemd/linger && "
    f"touch /var/lib/systemd/linger/{CONTAINER_LOGIN} && "
    f"systemctl start user@{CONTAINER_USER}.service"
)


def _start_user_manager(session: lxd.Container) -> None:
    """Make sure the container user's systemd manager is running.

    Not fatal: an agent ran without one until now, and a container whose
    systemd won't start it shouldn't stop the agent starting.
    """
    r = session.exec(
        ["sh", "-c", _START_USER_MANAGER],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if r.returncode != 0:
        print(
            "Warning: could not start the user's systemd manager in the "
            f"container: {r.stderr.strip()}",
            file=sys.stderr,
        )


# What a clipboard agent is told so that it reaches for wl-copy at all. Claude
# Code only copies with wl-copy when WAYLAND_DISPLAY is set, and the shims
# (aiab.bridge) don't care what it says — there is no compositor socket in the
# container any more, so the name is one nothing will be found at.
_CLIPBOARD_ENV = {"WAYLAND_DISPLAY": "aiab-bridge"}


def _session_env(
    cfg: agents.Agent,
    proxy_env: dict[str, str],
    work_dir: Path,
    agent: str,
    home_key: str,
    profile_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Environment for the agent or shell process inside the container.

    A profile's vars go in first and the directory's recorded `aiab env` vars
    on top, so the precedence is dir > profile: a profile is a reusable
    default, and a variable set for one directory is the more specific
    statement. Both are then overlaid with HOME, PATH, the user session's
    runtime dir and bus, the network-proxy vars, the clipboard and where to
    report a wait, which aiab manages and which stay authoritative.
    """
    env = dict(profile_env or {})
    env.update(state.get_env(work_dir, agent))
    env["HOME"] = CONTAINER_HOME
    env["PATH"] = _CONTAINER_PATH
    env.update(_USER_ENV)
    env.update(attention.env(home_key, cfg.attention))
    env.update(proxy_env)
    if cfg.clipboard:
        env.update(_CLIPBOARD_ENV)
    return env


def _resolve_profile(name: str | None, agent: str) -> profiles.Profile | None:
    """Look up a --profile name and check it applies to the agent being run.

    A profile that doesn't list the agent is an error rather than a silent
    no-op: `--profile openrouter copilot` asks for something that can't work,
    and quietly ignoring it would look like it had been applied.
    """
    if name is None:
        return None
    profile = profiles.get(name)
    if profile is None:
        known = ", ".join(profiles.names()) or "none"
        raise click.ClickException(f"no profile '{name}' (known: {known})")
    if not profiles.applies_to(profile, agent):
        scope = ", ".join(profile.get("agents") or [])
        raise click.ClickException(
            f"profile '{name}' applies to {scope}, not '{agent}'"
        )
    return profile


def _container_base(container: lxd.Container, agent: str) -> str:
    """The Ubuntu release a template or session container was built on.

    From the user.aiab_base marker, falling back to what the container's name
    implies for the ones built before the marker existed — which for anything
    but an alternate-base template means the old default (see
    aiab.release.base_from_container_name).
    """
    return container.get_config("user.aiab_base") or release.base_from_container_name(
        container.name, agent
    )


@main.command()
@click.argument("agent", type=AGENT_CHOICE)
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="run the agent for DIR (default: current directory)",
)
@click.option(
    "--add-mount",
    "add_mount",
    metavar="DIR",
    type=_DIR,
    multiple=True,
    help="mount DIR read-only and record it for this directory (repeatable)",
)
@click.option(
    "--add-mount-rw",
    "add_mount_rw",
    metavar="DIR",
    type=_DIR,
    multiple=True,
    help="mount DIR read-write and record it for this directory (repeatable)",
)
@click.option(
    "--base",
    "base_release",
    metavar="RELEASE",
    default=None,
    help="build/use Ubuntu RELEASE (e.g. 22.04, jammy or devel) and record it "
    "for this directory",
)
@click.option(
    "--profile",
    "profile_name",
    metavar="NAME",
    default=None,
    help="apply the named profile for this run (see `aiab profile list`)",
)
@click.option(
    "--no-git-guard",
    "no_git_guard",
    is_flag=True,
    help="don't shadow the repo's .git/hooks and .git/config (see git guard)",
)
@click.option(
    "--shell",
    is_flag=True,
    help="open an interactive shell instead of running the agent",
)
@click.option(
    "--no-tmux",
    "no_tmux",
    is_flag=True,
    help="don't wrap the session in tmux with an 'aiab monitor' pane",
)
@click.option(
    "--workshop",
    "workshop_name",
    metavar="NAME",
    default=None,
    help="run the agent in the project's Canonical Workshop workshop NAME "
    "instead of an aiab container (experimental)",
)
@click.argument("agent_args", nargs=-1, type=click.UNPROCESSED)
@click.pass_obj
def run(
    conn: lxd.Lxd,
    agent: str,
    for_dir: str | None,
    add_mount: tuple[str, ...],
    add_mount_rw: tuple[str, ...],
    base_release: str | None,
    profile_name: str | None,
    no_git_guard: bool,
    shell: bool,
    no_tmux: bool,
    workshop_name: str | None,
    agent_args: tuple[str, ...],
) -> None:
    """Run an agent in a container for a directory.

    Anything after `--` is passed straight through to the agent. When tmux
    is available, the session runs under tmux with an `aiab monitor` control
    pane below the agent; --no-tmux opts out.
    """
    cfg = agents.get(agent)
    if workshop_name is not None:
        _reject_with_workshop(
            ("--add-mount", bool(add_mount or add_mount_rw)),
            ("--base", base_release is not None),
            ("--profile", profile_name is not None),
        )
        # does not return
        _run_in_workshop(
            agent,
            workshop_name,
            _realdir(for_dir),
            not no_git_guard,
            shell,
            no_tmux,
            agent_args,
        )
    profile = _resolve_profile(profile_name, agent)
    isolated = bool(profile.get("isolated")) if profile else False
    # An isolated profile forks the agent's identity: its own credential store
    # and its own session container, so its credentials and environment can't
    # mix with the plain agent's. The *template* container stays keyed by the
    # agent alone — a profile never changes how the agent is installed.
    home_key = profiles.home_key(agent, profile_name, isolated)
    container_prefix = profiles.container_prefix(agent, profile_name, isolated)
    config_host_dir = lxd.agent_home_dir(home_key)

    work_dir = _realdir(for_dir)

    # --base records the directory's Ubuntu release (like --add-mount records a
    # mount), then uses it below; without it we use the directory's recorded
    # base, or the default.
    if base_release:
        try:
            state.set_base(work_dir, release.normalize(base_release))
        except ValueError as e:
            raise click.ClickException(str(e))
    dir_base = state.get_base(work_dir)

    # The session container's name is a pure function of the directory and the
    # prefix, so it is known before any LXD call — which both of the next two
    # steps need, and neither should pay an LXD round-trip for.
    session_name = lxd.container_name_for_dir(work_dir, container_prefix)

    # Wrap sessions in tmux (see the tmux control plane section).
    # Inside tmux already — ours or the user's — _watch_pane below splits the
    # current window instead, so this re-exec only fires on a bare terminal.
    use_tmux = not no_tmux and _tmux_usable()
    if use_tmux and "TMUX" not in os.environ:
        # does not return
        _reexec_under_tmux(_tmux_group(session_name), agent)

    # One-time prepare hooks (opencode's permissive config; a built-in
    # profile's credential setup, e.g. the OpenRouter key prompt). Both run
    # against the credential store this session will actually use.
    if cfg.prepare:
        cfg.prepare(config_host_dir)
    if profile_name:
        profile_prepare = profiles.PREPARE.get(profile_name)
        if profile_prepare:
            profile_prepare(config_host_dir)

    base = conn.container(release.base_container_name(agent, dir_base))
    session = conn.container_for_dir(work_dir, container_prefix)

    # A template built on a release other than the one now being asked for is
    # discarded so it is rebuilt from the right image. This only bites the
    # default template, whose bare name says "the default" rather than a
    # release, so it stops meaning what it did when DEFAULT_BASE moves.
    # Templates predating the marker are dated from their name instead.
    built_on = _container_base(base, agent) if base.exists() else dir_base
    stale_base = built_on != dir_base
    if stale_base:
        print(
            f"Template '{base.name}' was built on {built_on}, not {dir_base}; "
            "rebuilding ...",
            file=sys.stderr,
        )
        base.delete()

    # A session cloned from a different base — because the directory's base
    # changed since it was created, or because the template it came from was
    # just discarded — is dropped so it re-clones from the right template.
    if session.exists() and (stale_base or _container_base(session, agent) != dir_base):
        print(
            f"Directory base is now {dir_base}; rebuilding '{session.name}' ...",
            file=sys.stderr,
        )
        _destroy_session(session)

    if not base.exists():
        provision.provision_base(
            base,
            image=release.image_for(dir_base),
            base=dir_base,
            # Always the *agent's* own home, never a profile's: the template is
            # shared by every profile, so building it under an isolated
            # profile's credential store would hand that store to plain runs
            # too. Sessions that need a different one are repointed below.
            config_host_dir=lxd.agent_home_dir(agent),
            config_container_path=CONFIG_CONTAINER_PATH,
            config_device_name=f"{agent}config",
            install_cmds=cfg.install_cmds,
            container_user=CONTAINER_USER,
        )
    # The session lock is held from before the container starts, so a pending
    # stopper from an earlier session can't stop it out from under us mid-setup.
    with lifecycle.stop_when_idle(session, agent):
        session.ensure_started(base)
        # Record the base this session was cloned from, so a later base change
        # for the directory is detected and triggers a rebuild (above).
        session.set_config("user.aiab_base", dir_base)
        # The session inherits the template's config device, which points at
        # the agent's shared home; repoint it at this directory's own. What
        # stays shared is bind-mounted back on top in _apply_session_mounts.
        # Done every run rather than at creation so it self-heals, and for an
        # isolated profile the profile name is recorded too, so `aiab list` can
        # say which profile a container belongs to.
        session_home = state.session_home_dir(work_dir, home_key)
        session.set_device_source(f"{agent}config", session_home)
        if isolated:
            session.set_config("user.aiab_profile", profile_name or "")
        session.apply_limits(**state.get_limits(work_dir))

        run_cmd = _agent_command(cfg, agent_args, shell)
        container_cwd, applied_mounts = _apply_session_mounts(
            session,
            cfg,
            work_dir,
            add_mount,
            add_mount_rw,
            config_host_dir,
            session_home,
        )
        proxy_env = _apply_network_policy(conn, session, work_dir, agent, profile_name)

        # Shadow the repo's .git/hooks and .git/config so the agent can't plant
        # code there that would run on the *host*.
        # Read-write mounts can themselves be git repos, so guard their .git
        # too; read-only mounts can't be written, so they need no guard.
        if not no_git_guard:
            _apply_git_guard(session, work_dir, container_cwd, applied_mounts)

        # Let the agent tell the host when it is waiting on the user, so the
        # monitor can say so on the desktop (see aiab.attention).
        if cfg.attention:
            attention.install(session, work_dir, home_key, cfg.attention)

        _start_user_manager(session)

        # The host's clipboard, through the bridge rather than the compositor.
        # Sessions created while aiab still bind-mounted the Wayland socket
        # keep that device until something takes it out, so this does.
        if cfg.clipboard:
            bridge.install(session)
        for device in list(session.devices()):
            if device.startswith("wayland-"):
                session.remove_device(device)

        env = _session_env(
            cfg,
            proxy_env,
            work_dir,
            agent,
            home_key,
            profile.get("env") if profile else None,
        )
        with contextlib.ExitStack() as stack:
            # Served for as long as the agent runs, by this process.
            if cfg.clipboard:
                env.update(stack.enter_context(bridge.serve(work_dir)))
            stack.enter_context(
                _monitor_pane(
                    work_dir,
                    session.name,
                    enabled=use_tmux,
                    agent=agent,
                    profile_name=profile_name,
                )
            )
            rc = session.run_interactive(
                run_cmd,
                cwd=container_cwd,
                user=CONTAINER_USER,
                group=CONTAINER_USER,
                env=env,
            )
        # The agent may have exited into a background session (Claude Code's
        # /background) that's still using the container. If so, tell the user;
        # the idle-stopper keeps the container up until the session finishes
        # (see aiab.stopper).
        if lifecycle.has_live_background_session(session, agent):
            _notify_backgrounded(session, agent)
    sys.exit(rc)


# --------------------------------------------------------------------------
# run --workshop (experimental: run the agent in a Canonical Workshop workshop)
# --------------------------------------------------------------------------


def _reject_with_workshop(*options: tuple[str, bool]) -> None:
    """Refuse the `aiab run` options that the workshop definition owns."""
    for name, given in options:
        if given:
            raise click.UsageError(
                f"{name} doesn't apply with --workshop: mounts, the base and the "
                f"SDKs are set in the workshop's definition"
            )


def _run_in_workshop(
    agent: str,
    name: str,
    work_dir: Path,
    git_guard: bool,
    shell: bool,
    no_tmux: bool,
    agent_args: tuple[str, ...],
) -> NoReturn:
    """Run the agent in workshop `name` of the project containing work_dir.

    See aiab.workshop: the workshop is the user's, aiab only starts it, points
    the plugs it cares about at host directories, and runs the agent. As
    with `aiab run`, the session runs under tmux with an `aiab monitor` pane,
    whose mounts view changes the workshop.
    """
    command = _agent_command(agents.get(agent), agent_args, shell)
    use_tmux = not no_tmux and _tmux_usable()
    if use_tmux and "TMUX" not in os.environ:
        # One tmux group per workshop, as `aiab run` has one per container.
        group = _tmux_group(lxd.container_name_for_dir(work_dir, f"ws-{name}"))
        # does not return
        _reexec_under_tmux(group, agent)
    ws = workshop.Workshop(name=name, cwd=work_dir)
    try:
        sdk = workshop.agent_sdk(agent)
        info = workshop.bring_up(ws, sdk, git_guard)
        workshop.remember_workshop(info.project, name)
        workshop.check_login(ws, sdk)
        wanted = workshop.adoptions(ws, info, sdk, git_guard)
        host_hooks = info.project / ".git" / "hooks"
        if git_guard and host_hooks.is_dir():
            _reseed_tree(state.git_guard_dir(info.project) / "hooks", host_hooks)
        workshop.adopt_all(ws, wanted)
    except workshop.WorkshopError as e:
        raise click.ClickException(str(e))

    argv = ws.exec_argv(
        command,
        state.get_env(info.project, agent),
        workshop.workshop_cwd(info, work_dir),
    )
    if not use_tmux:
        os.execvp(argv[0], argv)
    with _monitor_pane(info.project, None, enabled=True, workshop_name=name):
        rc = subprocess.call(argv)
    sys.exit(rc)


# --------------------------------------------------------------------------
# shell
# --------------------------------------------------------------------------


def _tmux_session_group() -> str | None:
    """The session group the caller's tmux session belongs to, or None.

    A lone session reports no group and is named after the group it would be
    the first member of (see _tmux_group_member), so its name stands in.
    """
    r = subprocess.run(
        ["tmux", "display-message", "-p", "#{session_name}\t#{session_group}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    name, _, group = r.stdout.strip().partition("\t")
    return group or name or None


def _shell_identity(work_dir: Path) -> tuple[str, str | None] | None:
    """The (agent, isolated profile) whose container our tmux group holds.

    `aiab shell` asked from inside an agent's own window should not have to be
    told which agent that is. The group is named after the container
    (_tmux_group), and a container name is a pure function of the directory
    and the run that would create it, so the candidates are *computed* and
    compared rather than the name parsed — `claude-openrouter-proj-ab12c3`
    being either the openrouter profile in `proj` or plain claude in a
    directory called `openrouter-proj`, which only the comparison can tell
    apart.

    None when there is nothing to go on: not in tmux, or a session that isn't
    one of ours (a shell window of your own, say, or your own session).
    """
    group = _tmux_session_group()
    if group is None or not group.startswith(_TMUX_GROUP_PREFIX):
        return None
    container = group[len(_TMUX_GROUP_PREFIX) :]
    for agent in agents.AGENT_NAMES:
        for profile in [None, *profiles.isolated_names(agent)]:
            prefix = profiles.container_prefix(agent, profile, profile is not None)
            if lxd.container_name_for_dir(work_dir, prefix) == container:
                return agent, profile
    return None


@main.command(cls=click.Command)
@click.argument("agent", type=AGENT_CHOICE, required=False)
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="open the shell for DIR (default: current directory)",
)
@click.option(
    "--profile",
    "profile_name",
    metavar="NAME",
    default=None,
    help="the profile whose container to open a shell in (see `aiab profile " "list`)",
)
@click.option(
    "--pane",
    "as_pane",
    is_flag=True,
    help="put the shell in this window as a pane instead, so the monitor "
    "stays visible; asking again puts it back",
)
def shell(
    agent: str | None, for_dir: str | None, profile_name: str | None, as_pane: bool
) -> None:
    """Open, or switch to, a shell in this directory's container.

    Inside tmux this is a window of its own next to the agent's: the first ask
    opens it, every later one switches back to it, so `C-b l` toggles between
    the agent and a shell in the box it is working in. From a bare terminal it
    hands this terminal to that window, joining the directory's session group
    if agents are already running for it.

    --pane puts the same shell in the window you are looking at, under the
    agent and above its monitor pane, which is the only way to watch the
    monitor while working in the shell. Asking again with --pane puts it back
    in its own window. It is one shell either way: the pane keeps its process
    as it moves, so nothing running in it is lost.

    AGENT can be left out when asked from inside an agent's own aiab window —
    the session says which container it is for.
    """
    work_dir = _realdir(for_dir)
    # Resolved up front: it is also the question "is there a window to switch
    # to at all", which decides between the two halves below.
    session_id = shellwin.session()

    if agent is None:
        identity = _shell_identity(work_dir) if session_id else None
        if identity is None:
            raise click.UsageError(
                "say which agent's container to open a shell in "
                f"({', '.join(agents.AGENT_NAMES)}); only a shell asked for "
                "from inside an agent's own aiab window can tell by itself"
            )
        agent, group_profile = identity
        # An explicit --profile stays the user's: it names a container of its
        # own, which is a different thing to ask for than the one we are in.
        if profile_name is None:
            profile_name = group_profile

    profile = _resolve_profile(profile_name, agent)
    isolated = bool(profile.get("isolated")) if profile else False
    container = lxd.container_name_for_dir(
        work_dir, profiles.container_prefix(agent, profile_name, isolated)
    )

    if session_id is None:
        inner = shellwin.command(work_dir, agent, profile_name, _self_argv0())
        if _tmux_usable():
            # does not return
            _reexec_under_tmux(
                _tmux_group(container),
                shellwin.WINDOW_NAME,
                inner_argv=inner,
                mark=(shellwin.MARK, container),
            )
        # No tmux, so no window to switch to now or later: just be the shell.
        sys.exit(subprocess.run(inner).returncode)

    try:
        outcome = shellwin.show(
            work_dir,
            container,
            agent,
            as_pane=as_pane,
            profile=profile_name,
            argv0=_self_argv0(),
        )
    except shellwin.Error as e:
        raise click.ClickException(str(e))
    said = outcome.describe()
    print(f"{said[:1].upper()}{said[1:]}.", file=sys.stderr)


# --------------------------------------------------------------------------
# stop / remove
# --------------------------------------------------------------------------


def _session_for(
    conn: lxd.Lxd, agent: str, for_dir: str | None, profile_name: str | None
) -> lxd.Container:
    """Resolve the one session container a --for/--profile pair names.

    Shared by `aiab stop` and `aiab remove`, which both act on a single
    existing container rather than starting one. A non-isolated profile shares
    the plain agent's container, so naming one selects nothing extra — said out
    loud rather than silently ignored.
    """
    profile = _resolve_profile(profile_name, agent)
    isolated = bool(profile.get("isolated")) if profile else False
    if profile_name and not isolated:
        print(
            f"Note: profile '{profile_name}' is not isolated; targeting the "
            f"shared {agent} container.",
            file=sys.stderr,
        )
    return conn.container_for_dir(
        _realdir(for_dir), profiles.container_prefix(agent, profile_name, isolated)
    )


def _busy_reason(session: lxd.Container, agent: str) -> str | None:
    """Why taking this container down now would interrupt something, or None.

    `aiab stop` and `aiab mv` both have to stop a container that the user did
    not just exit, so both ask first. The two checks are the ones the
    idle-stopper itself makes (see aiab.stopper): the per-container lock, held
    shared by every live `aiab run`, and then the agent's own account of
    whether it left a session running in the background — Claude Code's
    /background keeps a conversation alive after the foreground process is
    gone, and stopping the container would kill it.
    """
    if lifecycle.session_in_use(session.name):
        return "a session is still using it"
    if lifecycle.has_live_background_session(session, agent):
        return f"{agent} has a session running in the background in it"
    return None


def _stop_session(session: lxd.Container) -> None:
    """Stop a session container and its proxy, leaving the container in place.

    Teardown order matches aiab.stopper's: the host-side proxy and its device
    go first, so neither can hold up a clean guest shutdown. Both halves run
    even on an already-stopped container, where they reap whatever a crashed
    session left behind.
    """
    lifecycle.stop_proxy(session.name)
    session.remove_device("netproxy")
    if session.status() == "RUNNING":
        session.stop(timeout=30)


def _destroy_session(session: lxd.Container) -> None:
    """Tear down a session container and its proxy (e.g. to rebuild it)."""
    _stop_session(session)
    session.delete()


@main.command()
@click.argument("agent", type=AGENT_CHOICE)
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="target the container for DIR (default: current directory)",
)
@click.option(
    "--profile",
    "profile_name",
    metavar="NAME",
    default=None,
    help="target the container the named profile runs in",
)
@click.option(
    "--force",
    is_flag=True,
    help="stop even if a session is still using the container",
)
@click.pass_obj
def stop(
    conn: lxd.Lxd,
    agent: str,
    for_dir: str | None,
    profile_name: str | None,
    force: bool,
) -> None:
    """Stop the session container for a directory, keeping it.

    A container stops itself a few minutes after its last session exits, so
    this is for stopping one now — to free its memory, or before moving the
    directory it belongs to. Everything in the container survives, so the next
    run starts it again rather than rebuilding it; `aiab remove` deletes it
    instead.

    Refuses while a session is using the container, or while the agent has a
    session running in the background there; --force stops it anyway.
    """
    session = _session_for(conn, agent, for_dir, profile_name)
    if not session.exists():
        print(f"No container '{session.name}' to stop.", file=sys.stderr)
        return
    # Asked before the status check, not after: `aiab run` takes the session
    # lock before it starts the container, so "stopped" and "in use" overlap
    # for as long as a run takes to bring one up.
    reason = None if force else _busy_reason(session, agent)
    if reason:
        raise click.ClickException(
            f"not stopping '{session.name}': {reason}. "
            "Exit the session first, or pass --force."
        )
    if session.status() != "RUNNING":
        print(f"Container '{session.name}' is not running.", file=sys.stderr)
        # Still worth a teardown pass: a crashed session can leave the proxy
        # running and its device attached on a container that is already down.
        _stop_session(session)
        return
    print(f"Stopping container '{session.name}' ...", file=sys.stderr)
    _stop_session(session)
    print(f"Stopped '{session.name}'.", file=sys.stderr)


@main.command()
@click.argument("agent", type=AGENT_CHOICE)
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="target the container for DIR (default: current directory)",
)
@click.option(
    "--profile",
    "profile_name",
    metavar="NAME",
    default=None,
    help="target the container the named profile runs in",
)
@click.pass_obj
def remove(
    conn: lxd.Lxd, agent: str, for_dir: str | None, profile_name: str | None
) -> None:
    """Delete the session container for a directory.

    The base/template container is left intact, so the next run clones a fresh
    one quickly. An isolated profile runs in its own container, so removing
    that one needs --profile.
    """
    session = _session_for(conn, agent, for_dir, profile_name)
    if not session.exists():
        print(f"No container '{session.name}' to remove.", file=sys.stderr)
        return
    print(f"Removing container '{session.name}' ...", file=sys.stderr)
    session.delete()
    lifecycle.stop_proxy(session.name)  # in case a crashed session left one behind
    print(f"Removed container '{session.name}'.", file=sys.stderr)


# --------------------------------------------------------------------------
# mv
# --------------------------------------------------------------------------

# How each record kind that state.move_dir() and state.prune_stale() report
# reads in this module's output.
_RECORD_LABELS = {
    "mounts": "mount record",
    "network": "network record",
    "base": "base record",
    "limits": "limits record",
    "env": "env record",
    "state": "state dir",
}


def _mv_moves_on_disk(old: Path, new: Path, after: bool) -> bool:
    """Whether `aiab mv` moves the directory itself, or only follows a move.

    Repairing records after a move you already made is the likelier way to
    reach this command — something broke, and that is why you went looking —
    so it is inferred from what is on disk rather than demanded as a flag:

        OLD exists, NEW doesn't   move the directory, then follow it
        OLD gone, NEW exists      records only; the move already happened
        neither exists            nothing to go on
        both exist                ambiguous, so --after has to say

    --after always means records-only, and never touches the filesystem.
    """
    if old == new:
        raise click.UsageError("OLD and NEW name the same directory")
    if after:
        if not new.is_dir():
            raise click.UsageError(f"{new} is not a directory")
        return False
    if old.is_dir() and new.exists():
        raise click.UsageError(
            f"{new} already exists; pass --after if OLD was already moved there"
        )
    if old.is_dir():
        if not new.parent.is_dir():
            raise click.UsageError(f"{new.parent} is not a directory")
        return True
    if new.is_dir():
        return False
    raise click.UsageError(f"neither {old} nor {new} is a directory")


@main.command()
@click.option(
    "--after",
    is_flag=True,
    help="OLD has already been moved to NEW; only update the records",
)
@click.argument("old", type=_DIR)
@click.argument("new", type=_DIR)
@click.pass_obj
def mv(conn: lxd.Lxd, after: bool, old: str, new: str) -> None:
    """Move a project directory, taking its aiab records with it.

    Everything aiab records for a directory — mounts, network policy, base
    release, limits, environment, and the state dir holding the saved setup
    script and each agent's session history — is keyed by the directory's
    path, so moving it with plain `mv` orphans the lot. Worse, the records
    then look like a deleted directory's, and `aiab gc` reclaims them.

    This moves the directory (or just follows a move already made, see
    --after) and re-keys every record to match. Mounts recorded *by other
    project directories* that point into this one are repointed too.

    The directory's session containers are removed, because their name and
    their mounts both derive from the old path; the next `aiab run` rebuilds
    one from the template. Nothing durable lives in them — the setup script
    and the agents' session state are in the state dir this command moves, and
    /setup-container restores the dev environment from the saved script.
    """
    old_dir, new_dir = _realdir(old), _realdir(new)
    move_on_disk = _mv_moves_on_disk(old_dir, new_dir, after)

    # Refuse rather than merge: both ends having a record of the same kind
    # means two directories' mounts, policies or session histories would have
    # to be reconciled, and only the user can say how.
    at_new = set(state.dir_records(new_dir))
    clash = [kind for kind in state.dir_records(old_dir) if kind in at_new]
    if clash:
        kinds = ", ".join(_RECORD_LABELS[kind] for kind in clash)
        raise click.ClickException(
            f"{new_dir} already has aiab records of its own ({kinds}); "
            f"move it somewhere else, or clear those with "
            f"`aiab forget --for {new_dir}` first."
        )

    # Every guard before any change, so a refusal leaves nothing half-done.
    sessions = list(_agent_containers(conn, old_dir))
    for agent, _prefix, session in sessions:
        reason = _busy_reason(session, agent)
        if reason:
            raise click.ClickException(
                f"not moving {old_dir}: {reason} ('{session.name}'). "
                "Exit the session first."
            )

    if move_on_disk:
        try:
            old_dir.rename(new_dir)
        except OSError as exc:
            # Across filesystems this is EXDEV, and copying a project tree is
            # not something to do behind the user's back.
            raise click.ClickException(
                f"could not move {old_dir} to {new_dir}: {exc}. "
                "Move it yourself, then re-run with --after."
            ) from exc
        print(f"Moved {old_dir} -> {new_dir}", file=sys.stderr)

    for _agent, _prefix, session in sessions:
        print(f"Removing session container '{session.name}' ...", file=sys.stderr)
        _destroy_session(session)

    moved = state.move_dir(old_dir, new_dir)
    for kind, where in moved.items():
        if kind == "sources":
            for directory in where:
                print(f"Repointed the mount recorded for {directory}", file=sys.stderr)
        elif where:
            print(f"Moved {_RECORD_LABELS[kind]} -> {where[0]}", file=sys.stderr)
    if not any(moved.values()):
        print(f"No aiab records for {old_dir}.", file=sys.stderr)
    if sessions:
        count = len(sessions)
        print(
            f"Removed {count} session container{'s' if count != 1 else ''}; "
            "the next `aiab run` rebuilds from the template.",
            file=sys.stderr,
        )


# --------------------------------------------------------------------------
# forget
# --------------------------------------------------------------------------


@main.command()
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="forget DIR instead of the current directory",
)
@click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="skip the confirmation prompt",
)
@click.pass_obj
def forget(conn: lxd.Lxd, for_dir: str | None, assume_yes: bool) -> None:
    """Delete everything aiab records for a directory.

    What `aiab gc` reclaims once a directory is gone, for one that is still
    here: the directory's session containers, its mount/network/base/limits/env
    records, and its state dir — which holds the saved setup script and each
    agent's session history for this directory. The directory itself is not
    touched, and neither is anything shared between directories (the agents'
    credentials, the global network policy, your profiles).

    Use it to clear the way for `aiab mv`, or to drop a directory you are done
    with without waiting to delete it.
    """
    target = _realdir(for_dir)
    sessions = list(_agent_containers(conn, target))
    for agent, _prefix, session in sessions:
        reason = _busy_reason(session, agent)
        if reason:
            raise click.ClickException(
                f"not forgetting {target}: {reason} ('{session.name}'). "
                "Exit the session first."
            )

    records = state.dir_records(target)
    if not records and not sessions:
        print(f"Nothing recorded for {target}.", file=sys.stderr)
        return

    # The only command here that destroys data for a directory you may still
    # be working in — `aiab gc` only ever touches directories that are gone —
    # so it says what will go and asks first.
    if not assume_yes:
        print(f"This will delete, for {target}:", file=sys.stderr)
        for _agent, _prefix, session in sessions:
            print(f"  - session container '{session.name}'", file=sys.stderr)
        for kind in records:
            detail = (
                " (saved setup script, each agent's session history)"
                if kind == "state"
                else ""
            )
            print(f"  - its {_RECORD_LABELS[kind]}{detail}", file=sys.stderr)
        click.confirm("Go ahead?", abort=True, err=True)

    for _agent, _prefix, session in sessions:
        print(f"Removing session container '{session.name}' ...", file=sys.stderr)
        _destroy_session(session)

    for kind, where in state.forget_dir(target).items():
        if where:
            print(f"Forgot {_RECORD_LABELS[kind]} for {target}", file=sys.stderr)


# --------------------------------------------------------------------------
# mount / unmount
# --------------------------------------------------------------------------


def _agent_containers(
    conn: lxd.Lxd, for_dir: Path
) -> Iterator[tuple[str, str, lxd.Container]]:
    """Yield (agent, prefix, Container) for a dir's existing session containers.

    Covers isolated-profile containers as well as plain agent containers
    (via profiles.session_prefixes) — otherwise mount/unmount would silently
    skip a running `claude-openrouter` session, and unmount in particular
    would leave a stale device on it since nothing else would ever remove it.

    The agent comes back alongside the prefix because a caller that means to
    *stop* a container has to ask the agent whether it left a session running
    in the background (see _busy_reason), and the prefix alone doesn't say
    which agent an isolated profile's container belongs to.
    """
    for agent in agents.AGENT_NAMES:
        for prefix in profiles.session_prefixes(agent):
            container = conn.container_for_dir(for_dir, prefix)
            if container.exists():
                yield agent, prefix, container


_workshop_option = click.option(
    "--workshop",
    "workshop_name",
    metavar="NAME",
    default=None,
    help="also change the project's Canonical Workshop workshop NAME "
    "(the workshops `aiab run --workshop` used here are changed anyway)",
)


def _for_workshops(
    target: Path, extra: str | None, op: Callable[[workshop.Workshop], None]
) -> bool:
    """Apply op to the directory's workshops: those `aiab run --workshop` has
    used for it, and `extra`. Return whether there were any.

    A failure in one is reported and the rest still go ahead; the command
    then fails at the end.
    """
    names = workshop.remembered_workshops(target)
    if extra and extra not in names:
        names.append(extra)
    failed = False
    for name in names:
        print(f"=== workshop {name} ===", file=sys.stderr)
        try:
            op(workshop.Workshop(name=name, cwd=target))
        except workshop.WorkshopError as e:
            print(f"Error: {e}", file=sys.stderr)
            failed = True
    if failed:
        raise click.ClickException("changing a workshop failed (see above)")
    return bool(names)


def _apply_recorded_mounts(
    container: lxd.Container, for_dir: Path
) -> list[tuple[Path, str, bool]]:
    """Add every mount recorded for for_dir to a container.

    Skips (with a warning) any whose source no longer exists, so a recreated
    container still comes up. Returns the applied mounts as
    (source, container_path, readonly) tuples, so the caller can git-guard the
    read-write ones (see _guard_mount).
    """
    applied: list[tuple[Path, str, bool]] = []
    for m in state.get_mounts(for_dir):
        source = Path(m["source"])
        if not source.is_dir():
            print(
                f"Warning: recorded mount {m['source']} not found; skipping",
                file=sys.stderr,
            )
            continue
        container_path = container.add_device(
            source, work_prefix=WORK_PREFIX, readonly=m["readonly"]
        )
        applied.append((source, container_path, m["readonly"]))
    return applied


@main.command()
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="target the containers for DIR (default: current directory)",
)
@click.option(
    "--ro/--rw",
    "readonly",
    default=True,
    help="mount read-only (the default) or read-write",
)
@_workshop_option
@click.argument("dirs", nargs=-1, required=True, metavar="DIR...", type=_DIR)
@click.pass_obj
def mount(
    conn: lxd.Lxd,
    for_dir: str | None,
    readonly: bool,
    workshop_name: str | None,
    dirs: tuple[str, ...],
) -> None:
    """Mount extra directories into a directory's containers and workshops."""
    target = _realdir(for_dir)
    paths = [Path(p).resolve() for p in dirs]

    # Persist for the directory first, so a later run / another agent (and a
    # recreated container) get the same mounts.
    for path in paths:
        state.set_mount(target, path, readonly=readonly)

    found = False
    for _agent, prefix, container in _agent_containers(conn, target):
        found = True
        print(f"=== {prefix} ({container.name}) ===", file=sys.stderr)
        if container.status() != "RUNNING":
            print(
                "Note: container is not running; mounts apply when it next " "starts.",
                file=sys.stderr,
            )
        for path in paths:
            container_path = container.add_device(
                path, work_prefix=WORK_PREFIX, readonly=readonly
            )
            # Guard read-write mounts that are git repos, mirroring `aiab run`,
            # so the agent can't plant host-firing hooks/config in them.
            if not readonly:
                _guard_mount(container, target, path, container_path)
    found |= _for_workshops(
        target,
        workshop_name,
        lambda ws: workshop.add_mounts(ws, paths, readonly),
    )
    if not found:
        print(
            "No containers exist for this directory yet; the mounts are "
            "recorded and will apply when you next run an agent here.",
            file=sys.stderr,
        )


@main.command()
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="target the containers for DIR (default: current directory)",
)
@_workshop_option
@click.argument("dirs", nargs=-1, required=True, metavar="DIR...", type=_DIR)
@click.pass_obj
def unmount(
    conn: lxd.Lxd,
    for_dir: str | None,
    workshop_name: str | None,
    dirs: tuple[str, ...],
) -> None:
    """Remove extra directory mounts from a directory's containers and
    workshops."""
    target = _realdir(for_dir)
    paths = [Path(p).resolve() for p in dirs]

    # Drop from the persistent record so it isn't replayed on the next run.
    for path in paths:
        if not state.remove_mount(target, path):
            print(f"Not recorded: {path}", file=sys.stderr)

    for _agent, prefix, container in _agent_containers(conn, target):
        print(f"=== {prefix} ({container.name}) ===", file=sys.stderr)
        for path in paths:
            if container.remove_dir_device(path):
                print(f"Unmounted {path}", file=sys.stderr)
            else:
                print(f"Not mounted: {path}", file=sys.stderr)
    _for_workshops(target, workshop_name, lambda ws: workshop.remove_mounts(ws, paths))


# --------------------------------------------------------------------------
# net
# --------------------------------------------------------------------------


def _parse_duration(text: str) -> float:
    """Parse a duration like '90s', '10m', '2h', '1d' into seconds.

    Bare numbers are minutes.
    """
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text.strip().lower())
    if not m:
        raise click.BadParameter(f"invalid duration {text!r} (try e.g. 10m, 2h)")
    scale = {"": 60, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return float(m.group(1)) * scale


def _format_expiry(expires: float | None) -> str:
    if expires is None:
        return ""
    remaining = expires - time.time()
    if remaining <= 0:
        return " (expired)"
    if remaining < 60:
        return f" (expires in {int(remaining)}s)"
    if remaining < 3600:
        return f" (expires in {int(remaining // 60)}m)"
    return f" (expires in {remaining / 3600:.1f}h)"


def _has_user_rules(policy: state.NetworkPolicy) -> bool:
    return bool(policy["allow"] or policy["deny"] or policy.get("agents"))


def _print_rules(policy: state.NetworkPolicy, indent: str = "  ") -> None:
    """Print a policy's allow/deny rules, all-agents first then per-agent."""
    for a in policy["allow"]:
        print(f"{indent}allow {a['domain']}{_format_expiry(a['expires'])}")
    for d in policy["deny"]:
        print(f"{indent}deny  {d}")
    for name, bucket in sorted(policy.get("agents", {}).items()):
        for a in bucket["allow"]:
            exp = _format_expiry(a["expires"])
            print(f"{indent}allow {a['domain']}{exp} [{name}]")
        for d in bucket["deny"]:
            print(f"{indent}deny  {d} [{name}]")


# A plain Group: the net commands only edit recorded state, so they skip the
# _Command machinery (the LXD connection) the other verbs need.
@main.group(cls=click.Group)
def net() -> None:
    """Manage a directory's network access policy.

    The default mode is restricted: the container gets no direct network
    access, and the agent is routed through a filtering proxy that admits
    only the agent's own API domains plus this directory's allowlist, and
    refuses its denylist. Use 'aiab net open' to opt a directory out. Mode
    changes take full effect the next time an agent starts; allow/deny apply
    immediately to running restricted sessions. 'aiab monitor' opens an
    interactive console that is prompted about unknown domains while the
    agent's request waits.
    """


_for_dir_option = click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="target DIR (default: current directory)",
)

_global_option = click.option(
    "--global",
    "global_",
    is_flag=True,
    help="apply to the global list shared by every directory",
)

_agent_option = click.option(
    "--agent",
    "agent",
    type=AGENT_CHOICE,
    default=None,
    help="scope the rule to one agent (default: all agents)",
)


def _net_target(for_dir: str | None, global_: bool) -> Path | None:
    """Resolve the target for a net allow/deny: None when global, else a dir.

    Errors if --global is combined with --for, since they pick rival targets.
    """
    if global_:
        if for_dir is not None:
            raise click.UsageError("--global cannot be combined with --for")
        return None
    return _realdir(for_dir)


def _scope_label(global_: bool, agent: str | None) -> str:
    """A trailing ' for X globally'-style suffix describing a rule's scope."""
    parts = []
    if agent:
        parts.append(f"for {agent}")
    if global_:
        parts.append("globally")
    return (" " + " ".join(parts)) if parts else ""


@net.command()
@_for_dir_option
def status(for_dir: str | None) -> None:
    """Show the network mode and allow/deny lists for a directory."""
    target = _realdir(for_dir)
    policy = state.get_network(target)
    print(f"{target}: {policy['mode']}")
    if policy["mode"] != state.MODE_RESTRICTED:
        return
    print("always allowed (built-in defaults):")
    print(f"  baseline (all agents): {', '.join(agents.BASELINE_DOMAINS)}")
    for name in agents.AGENT_NAMES:
        domains = agents.get(name).api_domains
        print(f"  {name}: {', '.join(domains) if domains else '(none)'}")
    if _has_user_rules(policy):
        print("rules:")
        _print_rules(policy)
    else:
        print("rules: (none)")
    global_policy = state.get_global_network()
    if _has_user_rules(global_policy):
        print("global rules (every directory):")
        _print_rules(global_policy)


@net.command()
@_for_dir_option
def restrict(for_dir: str | None) -> None:
    """Restrict a directory's containers to allowed domains only."""
    target = _realdir(for_dir)
    state.set_network_mode(target, state.MODE_RESTRICTED)
    print(f"Network mode for {target}: restricted", file=sys.stderr)
    print(
        "Takes full effect the next time an agent starts here.",
        file=sys.stderr,
    )


@net.command("open")
@_for_dir_option
def open_(for_dir: str | None) -> None:
    """Restore unrestricted network access for a directory."""
    target = _realdir(for_dir)
    state.set_network_mode(target, state.MODE_OPEN)
    print(f"Network mode for {target}: open", file=sys.stderr)
    print(
        "Running restricted sessions now pass all proxied traffic; direct "
        "network access returns the next time an agent starts here.",
        file=sys.stderr,
    )


@net.command()
@_for_dir_option
@click.option(
    "--duration",
    metavar="TIME",
    default=None,
    help="allow temporarily, e.g. 90s, 10m, 2h (bare numbers are minutes)",
)
@_global_option
@_agent_option
@click.argument("domains", nargs=-1, required=True, metavar="DOMAIN...")
def allow(
    for_dir: str | None,
    duration: str | None,
    global_: bool,
    agent: str | None,
    domains: tuple[str, ...],
) -> None:
    """Allow domains (and their subdomains) for a directory.

    Takes effect immediately in running restricted sessions. Re-allowing a
    domain replaces its expiry, so a plain `allow` makes a temporary grant
    permanent. --global allows the domains in every directory; --agent scopes
    them to one agent (the two axes combine).
    """
    target = _net_target(for_dir, global_)
    expires = time.time() + _parse_duration(duration) if duration else None
    scope = _scope_label(global_, agent)
    for domain in domains:
        state.add_network_allow(target, domain, expires, global_=global_, agent=agent)
        print(f"Allowed {domain}{_format_expiry(expires)}{scope}", file=sys.stderr)
    if (
        target is not None
        and state.get_network(target)["mode"] != state.MODE_RESTRICTED
    ):
        print(
            "Note: network mode here is open; the allowlist only takes "
            "effect after 'aiab net restrict'.",
            file=sys.stderr,
        )


@net.command()
@_for_dir_option
@_global_option
@_agent_option
@click.argument("domains", nargs=-1, required=True, metavar="DOMAIN...")
def deny(
    for_dir: str | None,
    global_: bool,
    agent: str | None,
    domains: tuple[str, ...],
) -> None:
    """Deny domains (and their subdomains) for a directory.

    Drops the domains from the allowlist and records them on the denylist,
    so requests fail fast instead of prompting a watch session. Takes effect
    immediately in running restricted sessions; 'aiab net allow' reverses
    it. The agent's own API domains cannot be denied. --global denies in every
    directory; --agent scopes to one agent (the two axes combine).
    """
    target = _net_target(for_dir, global_)
    scope = _scope_label(global_, agent)
    for domain in domains:
        state.add_network_deny(target, domain, global_=global_, agent=agent)
        print(f"Denied {domain}{scope}", file=sys.stderr)


# --------------------------------------------------------------------------
# base
# --------------------------------------------------------------------------


# A plain Command (no LXD): like the net verbs it only edits recorded state.
# A change is applied lazily — `aiab run` rebuilds the directory's container
# from the new base when it notices the recorded base differs from the one the
# existing container was cloned from.
@main.command(cls=click.Command)
@_for_dir_option
@click.argument("release_arg", required=False, metavar="[RELEASE]")
def base(for_dir: str | None, release_arg: str | None) -> None:
    """Show or set the Ubuntu release a directory's containers are built on.

    With no argument, prints the directory's base release and the default.
    Given a RELEASE (a version like 22.04, a codename like jammy, or 'devel'
    for the release in development), records it for the directory; 'default'
    clears it back to the built-in default. A
    change takes effect the next time an agent starts here — its container is
    rebuilt from the new base then.
    """
    target = _realdir(for_dir)

    if release_arg is None:
        current = state.get_base(target)
        print(f"{target}: {current}")
        if current != release.DEFAULT_BASE:
            print(f"default: {release.DEFAULT_BASE}")
        # The releases still in support, which is what you'd want to build on
        # — but not the limit: any version aiab can find an image for works.
        supported = ", ".join(f"{v} ({c})" for v, c in release.supported())
        print(f"supported releases: {supported}")
        devel = release.devel_version()
        if devel is not None:
            print(f"devel: {devel}")
        return

    if release_arg.strip().lower() == "default":
        canonical = release.DEFAULT_BASE
    else:
        try:
            canonical = release.normalize(release_arg)
        except ValueError as e:
            raise click.ClickException(str(e))
    state.set_base(target, canonical)
    print(f"Base release for {target}: {canonical}", file=sys.stderr)
    print(
        "Takes effect the next time an agent starts here "
        "(its container is rebuilt from the new base).",
        file=sys.stderr,
    )


# --------------------------------------------------------------------------
# limits
# --------------------------------------------------------------------------


@main.command(cls=click.Command)
@_for_dir_option
@click.option(
    "--cpu", "cpu", metavar="N", default=None, type=int, help="number of vCPUs"
)
@click.option(
    "--memory", "memory", metavar="SIZE", default=None, help="memory limit, e.g. 8GiB"
)
@click.option("--reset", "reset", is_flag=True, help="reset all limits to defaults")
def limits(
    for_dir: str | None,
    cpu: int | None,
    memory: str | None,
    reset: bool,
) -> None:
    """Show or set the resource limits for a directory's session containers.

    With no options, prints the current limits (or defaults). Specify one or
    more of --cpu, --memory to update individual limits; --reset restores both
    to their built-in defaults. Changes take effect the next time an agent
    starts here (limits are applied on every 'aiab run').

    \b
    Defaults: cpu=4, memory=8GiB.
    """
    target = _realdir(for_dir)

    if reset:
        state.set_limits(target, state.DEFAULT_LIMITS)
        print(f"Resource limits for {target}: reset to defaults", file=sys.stderr)
        return

    if cpu is None and memory is None:
        current = state.get_limits(target)
        print(f"{target}:")
        print(f"  cpu:    {current['cpu']}")
        print(f"  memory: {current['memory']}")
        defs = state.DEFAULT_LIMITS
        if current != defs:
            print(f"defaults: cpu={defs['cpu']} memory={defs['memory']}")
        return

    try:
        if cpu is not None:
            cpu = state.parse_cpu(cpu)
        if memory is not None:
            memory = state.parse_memory(memory)
    except ValueError as e:
        raise click.BadParameter(str(e))

    current = state.get_limits(target)
    if cpu is not None:
        current["cpu"] = cpu
    if memory is not None:
        current["memory"] = memory
    state.set_limits(target, current)

    parts = []
    if cpu is not None:
        parts.append(f"cpu={cpu}")
    if memory is not None:
        parts.append(f"memory={memory}")
    print(f"Resource limits for {target}: {', '.join(parts)}", file=sys.stderr)
    print(
        "Takes effect the next time an agent starts here.",
        file=sys.stderr,
    )


# --------------------------------------------------------------------------
# env
# --------------------------------------------------------------------------


# Variables aiab sets itself when launching an agent (see _session_env); they
# always win over recorded vars, so refuse to record them and avoid the
# surprise of a setting that silently has no effect.
_RESERVED_ENV = ("HOME", "PATH")


# A plain Group (like net): these verbs only edit recorded state. The recorded
# vars are merged into the agent process on the next `aiab run` here.
@main.group(cls=click.Group)
def env() -> None:
    """Manage environment variables injected into a directory's agents.

    Variables are recorded per directory and, by default, apply to every agent
    run there; pass --agent to scope a variable to a single agent (an
    agent-specific value overrides the directory-wide one). Changes take effect
    the next time an agent starts here. HOME, PATH, and the user-session,
    network-proxy and clipboard variables are managed by aiab and stay
    authoritative.
    """


_env_agent_option = click.option(
    "--agent",
    "agent",
    type=AGENT_CHOICE,
    default=None,
    help="scope to one agent (default: all agents in the directory)",
)


def _env_scope(agent: str | None) -> str:
    return f"agent '{agent}'" if agent else "all agents"


@env.command("set")
@_for_dir_option
@_env_agent_option
@click.argument("name")
@click.argument("value")
def env_set(for_dir: str | None, agent: str | None, name: str, value: str) -> None:
    """Set environment variable NAME to VALUE for a directory."""
    if name in _RESERVED_ENV:
        raise click.ClickException(f"{name} is managed by aiab and can't be set here")
    target = _realdir(for_dir)
    state.set_env(target, agent or state.ENV_ALL_AGENTS, name, value)
    print(f"Set {name} for {target} ({_env_scope(agent)})", file=sys.stderr)
    print("Takes effect the next time an agent starts here.", file=sys.stderr)


@env.command("unset")
@_for_dir_option
@_env_agent_option
@click.argument("name")
def env_unset(for_dir: str | None, agent: str | None, name: str) -> None:
    """Remove environment variable NAME for a directory."""
    target = _realdir(for_dir)
    if state.unset_env(target, agent or state.ENV_ALL_AGENTS, name):
        print(f"Unset {name} for {target} ({_env_scope(agent)})", file=sys.stderr)
    else:
        print(
            f"No {name} recorded for {target} ({_env_scope(agent)})",
            file=sys.stderr,
        )


@env.command("list")
@_for_dir_option
def env_list(for_dir: str | None) -> None:
    """Show recorded environment variables for a directory."""
    target = _realdir(for_dir)
    buckets = state.list_env(target)
    if not buckets:
        print(f"{target}: (none)")
        return
    print(f"{target}:")
    # Directory-wide bucket first, then per-agent buckets alphabetically.
    for bucket, variables in sorted(
        buckets.items(), key=lambda kv: (kv[0] != state.ENV_ALL_AGENTS, kv[0])
    ):
        label = "all agents" if bucket == state.ENV_ALL_AGENTS else bucket
        print(f"  {label}:")
        for k, v in sorted(variables.items()):
            print(f"    {k}={v}")


# --------------------------------------------------------------------------
# profile
# --------------------------------------------------------------------------


def _print_profile(name: str, profile: profiles.Profile, builtin: bool) -> None:
    """Print one profile as an indented block under its name."""
    tag = " (built-in)" if builtin else ""
    print(f"{name}{tag}")
    if profile.get("description"):
        print(f"  {profile['description']}")
    scope = ", ".join(profile.get("agents") or []) or "any agent"
    print(f"  agents:   {scope}")
    print(f"  isolated: {'yes' if profile.get('isolated') else 'no'}")
    if profile.get("allow"):
        print(f"  allow:    {', '.join(profile['allow'])}")
    for k, v in sorted(profile.get("env", {}).items()):
        print(f"  env:      {k}={v}")


@main.group(cls=click.Group)
def profile() -> None:
    """Manage named bundles of settings selected with `aiab run --profile`.

    A profile carries environment variables, extra domains to allow in
    restricted mode, and whether the session gets its own credential store. It
    is chosen per run rather than recorded against a directory, so the same
    directory can be used with and without one. Built-in profiles ship with
    aiab and can't be edited or removed.
    """


def _parse_env_assignments(assignments: tuple[str, ...]) -> dict[str, str]:
    """Parse repeated NAME=VALUE options into a dict."""
    env: dict[str, str] = {}
    for item in assignments:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise click.ClickException(f"--env expects NAME=VALUE, got '{item}'")
        if name in _RESERVED_ENV:
            raise click.ClickException(
                f"{name} is managed by aiab and can't be set here"
            )
        env[name] = value
    return env


@profile.command("add")
@click.argument("name")
@click.option(
    "--agent",
    "agent_scope",
    type=AGENT_CHOICE,
    multiple=True,
    help="restrict the profile to this agent (repeatable; default: any agent)",
)
@click.option(
    "--isolated/--no-isolated",
    default=False,
    help="give the profile its own credential store and session container",
)
@click.option(
    "--env",
    "env_assignments",
    metavar="NAME=VALUE",
    multiple=True,
    help="environment variable to inject (repeatable)",
)
@click.option(
    "--allow",
    "allow_domains",
    metavar="DOMAIN",
    multiple=True,
    help="domain to allow while in restricted mode (repeatable)",
)
@click.option("--description", default=None, help="one-line description")
def profile_add(
    name: str,
    agent_scope: tuple[str, ...],
    isolated: bool,
    env_assignments: tuple[str, ...],
    allow_domains: tuple[str, ...],
    description: str | None,
) -> None:
    """Record a user profile called NAME, replacing any existing one."""
    if not profiles.valid_name(name):
        raise click.ClickException(
            f"'{name}' isn't a usable profile name — profile names end "
            "up in container names, so use lowercase letters, digits and "
            f"hyphens only, up to {profiles.MAX_NAME_LEN} characters"
        )
    if name in profiles.BUILTIN:
        raise click.ClickException(
            f"'{name}' is a built-in profile and can't be replaced"
        )
    if name in agents.AGENT_NAMES:
        raise click.ClickException(
            f"'{name}' is an agent name; a profile sharing it would "
            "make container names ambiguous"
        )

    new: profiles.Profile = {}
    if description:
        new["description"] = description
    if agent_scope:
        new["agents"] = list(agent_scope)
    if isolated:
        new["isolated"] = True
    env = _parse_env_assignments(env_assignments)
    if env:
        new["env"] = env
    if allow_domains:
        new["allow"] = list(allow_domains)

    state.set_profile(name, dict(new))
    print(f"Recorded profile '{name}'.", file=sys.stderr)
    _print_profile(name, new, builtin=False)


@profile.command("remove")
@click.argument("name")
def profile_remove(name: str) -> None:
    """Remove the user profile called NAME."""
    if name in profiles.BUILTIN:
        raise click.ClickException(
            f"'{name}' is a built-in profile and can't be removed"
        )
    if state.remove_profile(name):
        print(f"Removed profile '{name}'.", file=sys.stderr)
    else:
        print(f"No profile '{name}' recorded.", file=sys.stderr)


@profile.command("list")
def profile_list() -> None:
    """Show every profile, built-in and user-defined."""
    known = profiles.names()
    if not known:
        print("No profiles.", file=sys.stderr)
        return
    for i, name in enumerate(known):
        if i:
            print()
        entry = profiles.get(name)
        assert entry is not None  # names() only yields resolvable names
        _print_profile(name, entry, builtin=name in profiles.BUILTIN)


@profile.command("show")
@click.argument("name")
def profile_show(name: str) -> None:
    """Show one profile in detail."""
    entry = profiles.get(name)
    if entry is None:
        raise click.ClickException(f"no profile '{name}' (see `aiab profile list`)")
    _print_profile(name, entry, builtin=name in profiles.BUILTIN)


# --------------------------------------------------------------------------
# opencode
# --------------------------------------------------------------------------

# opencode merges several config sources, with an OPENCODE_CONFIG file ranking
# above the global config and — unlike an env var or the stored `opencode auth
# login` — able to override a logged-in provider key (config > auth > env).
# `aiab opencode config` keeps a per-directory overlay here and points opencode
# at it via an OPENCODE_CONFIG var injected for the opencode agent (see `aiab
# env`), so a directory can use its own key/model while every other directory
# keeps the shared login. The overlay lives in the directory's state dir,
# mounted at STATE_MOUNT, so it survives container recreation and the agent can
# read it, but it never lands in the repo tree.
_OPENCODE_OVERLAY = "opencode.json"
_OPENCODE_CONFIG_ENV = "OPENCODE_CONFIG"


def _json_set(data: dict, dotted: str, value: Any) -> None:
    """Set a nested key (dotted path) in data, creating intermediate dicts."""
    *parents, last = dotted.split(".")
    cur = data
    for part in parents:
        child = cur.get(part)
        if not isinstance(child, dict):
            child = {}
            cur[part] = child
        cur = child
    cur[last] = value


def _json_unset(data: dict, dotted: str) -> bool:
    """Remove a nested key (dotted path) from data, pruning emptied parents.

    Returns True if the key was present.
    """
    *parents, last = dotted.split(".")
    cur = data
    chain: list[tuple[dict, str]] = []
    for part in parents:
        child = cur.get(part)
        if not isinstance(child, dict):
            return False
        chain.append((cur, part))
        cur = child
    if last not in cur:
        return False
    del cur[last]
    for parent, part in reversed(chain):
        if parent[part]:
            break
        del parent[part]
    return True


def _parse_config_value(raw: str) -> Any:
    """Read a CLI value as JSON (so true/false/numbers work), else as a str."""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _write_json(path: Path, data: dict) -> None:
    with path.open("w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# A plain Group (like net/env): only edits recorded state, no LXD.
@main.group(cls=click.Group)
def opencode() -> None:
    """opencode-specific per-directory configuration."""


@opencode.command("config")
@_for_dir_option
@click.option(
    "--unset", "unset", is_flag=True, help="remove PATH instead of setting it"
)
@click.argument("path", required=False)
@click.argument("value", required=False)
def opencode_config(
    for_dir: str | None, unset: bool, path: str | None, value: str | None
) -> None:
    """Show or edit this directory's opencode config overlay.

    With no PATH, prints the overlay. Given a dotted PATH and VALUE, sets that
    key (e.g. `provider.openrouter.options.apiKey sk-or-...`, or `model
    anthropic/claude-sonnet-4-6`) in a per-directory opencode.json and points
    opencode at it via OPENCODE_CONFIG — overriding the shared login for this
    directory only. `--unset PATH` removes a key. VALUE is read as JSON when it
    parses (so true/false/numbers work), otherwise as a string. Takes effect
    the next time opencode starts here.
    """
    target = _realdir(for_dir)
    overlay_path = state.dir_state_dir(target) / _OPENCODE_OVERLAY
    container_path = f"{STATE_MOUNT}/{_OPENCODE_OVERLAY}"

    def _load() -> dict:
        try:
            with overlay_path.open() as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    if path is None:
        if unset:
            raise click.ClickException("--unset needs a PATH")
        data = _load()
        if not data:
            print(f"{target}: (no opencode overlay)")
            return
        print(f"{target} ({container_path}):")
        print(json.dumps(data, indent=2))
        return

    data = _load()

    if unset:
        if value is not None:
            raise click.ClickException("pass either VALUE or --unset, not both")
        if not _json_unset(data, path):
            print(f"No {path} in opencode overlay for {target}", file=sys.stderr)
            return
        if data:
            _write_json(overlay_path, data)
        else:
            # Last key gone: drop the overlay file and the OPENCODE_CONFIG pointer.
            overlay_path.unlink(missing_ok=True)
            state.unset_env(target, "opencode", _OPENCODE_CONFIG_ENV)
        print(f"Unset {path} for {target}", file=sys.stderr)
        print("Takes effect the next time opencode starts here.", file=sys.stderr)
        return

    if value is None:
        raise click.ClickException("setting PATH needs a VALUE (or use --unset)")

    _json_set(data, path, _parse_config_value(value))
    _write_json(overlay_path, data)
    state.set_env(target, "opencode", _OPENCODE_CONFIG_ENV, container_path)
    print(f"Set {path} for {target} (opencode)", file=sys.stderr)
    print("Takes effect the next time opencode starts here.", file=sys.stderr)
    if state.get_network(target)["mode"] == state.MODE_RESTRICTED:
        print(
            "Network here is restricted; if this points opencode at a new "
            "provider, allow its API domain with 'aiab net allow'.",
            file=sys.stderr,
        )


# --container is set by the `aiab run` tmux pane (see _monitor_pane); it names
# the session container whose live mounts the mounts view should edit. Hidden
# because it is plumbing, not something a user types by hand.
_container_option = click.option(
    "--container", "container_name", metavar="NAME", default=None, hidden=True
)

# --agent and --profile come from the same pane, and say which run the
# container belongs to. The container name alone doesn't: a shell opened in it
# has to be the same kind of session the agent is (its config, its credential
# store), which is what the Shell button needs these for. Hidden for the same
# reason as --container.
_monitor_agent_option = click.option(
    "--agent", "agent", metavar="NAME", default=None, hidden=True
)
_monitor_profile_option = click.option(
    "--profile", "profile_name", metavar="NAME", default=None, hidden=True
)


# A plain Command (like the net group): the monitor only reads/writes recorded
# state and drives LXD lazily from the TUI, so it skips the _Command machinery
# (the LXD connection) the container verbs need.
@main.command(cls=click.Command)
@_for_dir_option
@_container_option
@_monitor_agent_option
@_monitor_profile_option
@click.option(
    "--workshop",
    "workshop_name",
    metavar="NAME",
    default=None,
    help="Show workshop NAME on the Workshop tab first.",
)
def monitor(
    for_dir: str | None,
    container_name: str | None,
    agent: str | None,
    profile_name: str | None,
    workshop_name: str | None,
) -> None:
    """Open the interactive session control panel for a directory.

    Up to six tabs in one pane (switch with header buttons or hotkeys 1-6;
    `m`, `p`, `l` and `w` also jump to Mounts, Ports, Limits and Workshop):

    \b
      * Network — tails the filtering-proxy logs for this directory's
        containers; while it runs the proxy holds requests for unknown
        domains and prompts here to allow or deny each one (instead of
        refusing them outright), as a row of clickable buttons;
      * Domains — shows recorded domain policy for this directory;
      * Mounts — the directory's recorded extra mounts, each with a
        read-only/read-write toggle and a remove button, plus an input
        (with path completion) to add a new one. Edits are recorded and,
        on a running session, take effect live; they also change the
        definitions of the directory's workshops (`aiab run --workshop`);
      * Ports — shows recorded port forwarding rules for this directory;
      * Limits — shows recorded resource limits for this directory;
      * Workshop — when the directory has workshops (`aiab run
        --workshop`): a workshop's SDKs and plugs. Connect and Disconnect
        act at once; adding or removing an SDK edits the definition, which
        Apply applies in place (`workshop refresh --in-place`) and Rebuild,
        pressed twice, applies with a rebuild. Edit opens the definition in
        $EDITOR in a tmux window.

    Each prompt is a row of clickable buttons. `aiab run` opens this in a tmux
    pane automatically; it also works standalone in any terminal. In the pane
    `aiab run` opens, the **Shell** button (or `S`) opens or switches to a
    shell window in the session container, the same as `aiab shell`.
    """
    # Imported here rather than at module scope so that textual (and the rest
    # of the UI) is only loaded by the one command that draws it, keeping
    # every other `aiab` invocation's startup cheap.
    from . import monitor_tui

    sys.exit(
        monitor_tui.monitor(
            _realdir(for_dir), container_name, agent, profile_name, workshop_name
        )
    )


# --------------------------------------------------------------------------
# upgrade
# --------------------------------------------------------------------------


def _upgrade_templates(
    conn: lxd.Lxd, which: tuple[str, ...], system_packages: bool
) -> None:
    """Upgrade every template container of the named agents (default: all)."""
    targets = which or agents.AGENT_NAMES
    instance_names = conn.instances()
    updated = skipped = 0
    for agent in targets:
        cfg = agents.get(agent)
        names = release.base_names_for_agent(agent, instance_names)
        if not names:
            # Report the bare agent so an explicit `which` still prints a skip.
            names = [agent]
        for name in names:
            print(f"=== {name} ===", file=sys.stderr)
            ok = provision.update_template(
                conn.container(name),
                update_cmds=cfg.upgrade_cmds,
                container_user=CONTAINER_USER,
                system_packages=system_packages,
            )
            updated += ok
            skipped += not ok
    print(f"Done: {updated} updated, {skipped} skipped.", file=sys.stderr)


def _session_source_dir(container: lxd.Container) -> Path | None:
    """The directory a session container was made for, from its source device."""
    for dev_name, dev in container.devices().items():
        if dev.get("type") == "disk" and lxd.is_source_device(dev_name, container.name):
            source = dev.get("source")
            return Path(source) if source else None
    return None


def _all_sessions(
    conn: lxd.Lxd, which: tuple[str, ...]
) -> Iterator[tuple[str, Path, lxd.Container]]:
    """Yield (agent, dir, container) for every session container of the agents.

    A container's agent is worked out by recomputing its name from the
    directory on its source device, under each of the agent's prefixes, rather
    than by parsing the name. One whose directory has gone is skipped with a
    note: it has no network policy to upgrade it under, and `aiab gc` would
    remove it anyway.
    """
    targets = which or agents.AGENT_NAMES
    for name in sorted(conn.instances()):
        if release.is_base_container_name(name, agents.AGENT_NAMES):
            continue
        container = conn.container(name)
        source = _session_source_dir(container)
        if source is None:
            continue
        for agent in targets:
            if any(
                lxd.container_name_for_dir(source, prefix) == name
                for prefix in profiles.session_prefixes(agent)
            ):
                if source.is_dir():
                    yield agent, source, container
                else:
                    print(
                        f"Skipping '{name}': {source} no longer exists "
                        "(see 'aiab gc').",
                        file=sys.stderr,
                    )
                break


def _upgrade_session(
    conn: lxd.Lxd,
    container: lxd.Container,
    agent: str,
    work_dir: Path,
    system_packages: bool,
) -> bool:
    """Upgrade one session container in place; return whether it worked.

    A stopped container is started for the upgrade, with its NIC set the way
    the directory's network policy says (as the next `aiab run` would), and
    stopped again afterwards unless a session has started in it meanwhile. In
    restricted mode the upgrade goes through a proxy of its own that also
    allows the agent's upgrade_domains (see lifecycle.upgrade_proxy).
    """
    cfg = agents.get(agent)
    print(f"=== {container.name} ({work_dir}) ===", file=sys.stderr)
    # Asked before taking the lock ourselves, which would make it say yes.
    busy = lifecycle.session_in_use(container.name)
    started = False
    ok = True
    with lifecycle.hold_session_lock(container):
        if container.status() != "RUNNING":
            nics = conn.profile_nic_names()
            if state.get_network(work_dir)["mode"] == state.MODE_RESTRICTED:
                container.mask_profile_devices(nics)
            else:
                container.unmask_profile_devices(nics)
            print(f"Starting '{container.name}' ...", file=sys.stderr)
            container.start()
            started = True
        else:
            busy = busy or lifecycle.has_live_background_session(container, agent)
        # The NIC as it actually is, not as the policy says it should be: a
        # running container only takes a mode change on its next run.
        masked = any(dev.get("type") == "none" for dev in container.devices().values())
        profile_name = container.get_config("user.aiab_profile") or None
        try:
            with contextlib.ExitStack() as stack:
                env = (
                    stack.enter_context(
                        lifecycle.upgrade_proxy(
                            container, work_dir, agent, profile_name
                        )
                    )
                    if masked
                    else {}
                )
                provision.upgrade_in_place(
                    container,
                    update_cmds=cfg.upgrade_cmds,
                    system_packages=system_packages,
                    env=env,
                )
        except subprocess.CalledProcessError as e:
            ok = False
            print(f"Upgrade failed: {e}", file=sys.stderr)
            if masked:
                log = netproxy.PROXY_DIR / f"{container.name}.log"
                print(
                    f"The network is restricted here; if something was refused, "
                    f"{log} names it, and 'aiab net allow --for {work_dir}' "
                    "lets it through.",
                    file=sys.stderr,
                )
    if started:
        if lifecycle.session_in_use(container.name):
            print(
                f"Leaving '{container.name}' running: a session started in it.",
                file=sys.stderr,
            )
        else:
            print(f"Stopping '{container.name}' ...", file=sys.stderr)
            _stop_session(container)
    elif busy and ok:
        print(
            f"{agent} is running in '{container.name}'; restart it to pick up "
            "the new version.",
            file=sys.stderr,
        )
    if ok:
        print(f"'{container.name}' upgraded.\n", file=sys.stderr)
    return ok


@main.command()
@click.argument("which", nargs=-1, type=AGENT_CHOICE, metavar="[AGENT]...")
@click.option(
    "--template",
    "templates",
    is_flag=True,
    help="upgrade the agents' template containers",
)
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="upgrade the containers for DIR (default: current directory)",
)
@click.option(
    "--all",
    "all_dirs",
    is_flag=True,
    help="upgrade the agents' containers for every directory",
)
@click.option(
    "--system-packages/--no-system-packages",
    default=None,
    help="also apt dist-upgrade the container "
    "(default: on for templates, off otherwise)",
)
@click.pass_obj
def upgrade(
    conn: lxd.Lxd,
    which: tuple[str, ...],
    templates: bool,
    for_dir: str | None,
    all_dirs: bool,
    system_packages: bool | None,
) -> None:
    """Reinstall agents in place, fetching their latest versions.

    By default upgrades the agents' containers for the current directory (or
    DIR with --for); --all does every directory's, and --template the
    templates new containers are cloned from. With no AGENT, every agent.

    A stopped container is started for the upgrade and stopped again. An agent
    running in the container keeps its old version until restarted. In
    restricted network mode the upgrade goes through the directory's rules,
    plus the domains the agent's installer needs.
    """
    if sum([templates, all_dirs, for_dir is not None]) > 1:
        raise click.UsageError("--template, --for and --all are exclusive")
    if templates:
        _upgrade_templates(conn, which, system_packages is not False)
        return

    if all_dirs:
        sessions = list(_all_sessions(conn, which))
    else:
        work_dir = _realdir(for_dir)
        sessions = [
            (agent, work_dir, container)
            for agent, _prefix, container in _agent_containers(conn, work_dir)
            if not which or agent in which
        ]
    if not sessions:
        where = "" if all_dirs else f" for {_realdir(for_dir)}"
        print(f"No containers to upgrade{where}.", file=sys.stderr)
        return
    failed = [
        container.name
        for agent, work_dir, container in sessions
        if not _upgrade_session(conn, container, agent, work_dir, bool(system_packages))
    ]
    upgraded = len(sessions) - len(failed)
    print(f"Done: {upgraded} upgraded, {len(failed)} failed.", file=sys.stderr)
    if failed:
        raise click.ClickException(f"upgrade failed for: {', '.join(failed)}")


@main.command("upgrade-templates", hidden=True)
@click.argument("which", nargs=-1, type=AGENT_CHOICE, metavar="[AGENT]...")
@click.pass_obj
def upgrade_templates(conn: lxd.Lxd, which: tuple[str, ...]) -> None:
    """Deprecated: use `aiab upgrade --template`."""
    print(
        "Note: 'aiab upgrade-templates' is now 'aiab upgrade --template'.",
        file=sys.stderr,
    )
    _upgrade_templates(conn, which, True)


# --------------------------------------------------------------------------
# list
# --------------------------------------------------------------------------


def _fmt_mount(dev: dict[str, str]) -> str:
    line = f"{dev.get('source', '?')} -> {dev.get('path', '?')}"
    if str(dev.get("readonly", "false")).lower() == "true":
        line += " (ro)"
    return line


def _fmt_network(policy: state.NetworkPolicy, masked: bool) -> str:
    """Describe a container's network state for `aiab list`.

    Combines the directory's recorded policy with whether the container's NIC
    is actually masked right now, flagging the gap when a mode change hasn't
    been applied yet (that only happens when an agent next starts).
    """
    line = policy["mode"]
    if policy["mode"] == state.MODE_RESTRICTED:
        n = len(policy["allow"])
        if n:
            line += f" ({n} allowed domain{'s' if n != 1 else ''})"
    if (policy["mode"] == state.MODE_RESTRICTED) != masked:
        line += ", applies on next run"
    return line


def _print_container(conn: lxd.Lxd, name: str, status: str) -> None:
    container = conn.container(name)
    devices = container.devices()
    source = None
    extras = []
    # A 'none' device is the NIC mask restricted mode adds (see aiab net).
    masked = any(dev.get("type") == "none" for dev in devices.values())
    for dev_name, dev in sorted(devices.items()):
        if dev.get("type") != "disk" or not dev_name.startswith("dir-"):
            continue
        if lxd.is_source_device(dev_name, name):
            source = dev
        else:
            extras.append(dev)

    print(f"{name}  [{status}]")
    # Set on isolated-profile sessions only (see the `run` command); read here
    # so `aiab list` can say which profile a container belongs to.
    profile_name = container.get_config("user.aiab_profile")
    if profile_name:
        print(f"  profile: {profile_name}")
    print(f"  source: {_fmt_mount(source)}" if source else "  source: (none)")
    for dev in extras:
        print(f"  mount:  {_fmt_mount(dev)}")
    if source and "source" in source:
        policy = state.get_network(source["source"])
        print(f"  network: {_fmt_network(policy, masked)}")


# --------------------------------------------------------------------------
# transcript-grep
# --------------------------------------------------------------------------


def _print_hit(hit: transcripts.Hit) -> None:
    when = (hit.last_time or "")[:16].replace("T", " ")
    where = (
        hit.source.project or f"{hit.cwd or '?'} (shared {hit.source.home_key} home)"
    )
    print(f"{where}  [{hit.source.home_key}]  {when}")
    if hit.title:
        print(f"  {hit.title}")
    for role, snippet in hit.snippets:
        print(f"  {role}: {snippet}")
    more = hit.count - len(hit.snippets)
    if more > 0:
        print(f"  ... and {more} more match{'es' if more != 1 else ''}")
    resume = transcripts.resume_command(hit)
    if resume:
        print(f"  resume: {resume}")
    elif hit.path.stem == hit.session_id:
        print(f"  file: {hit.path}")
    else:
        # One database holding many sessions (opencode's).
        print(f"  file: {hit.path} (session {hit.session_id})")


@main.command(name="transcript-grep")
@click.argument("pattern")
@click.option("-i", "--ignore-case", is_flag=True, help="match case-insensitively")
@click.option(
    "-F",
    "--fixed-strings",
    is_flag=True,
    help="treat PATTERN as a literal string, not a regular expression",
)
@click.option(
    "--tools",
    is_flag=True,
    help="search tool calls and their output too, not just the conversation",
)
def transcript_grep(
    pattern: str, ignore_case: bool, fixed_strings: bool, tools: bool
) -> None:
    """Find agent sessions, in any directory, whose transcript matches PATTERN.

    PATTERN is a Python regular expression. Claude Code and opencode
    sessions are searched. Each match shows the directory it ran in and the command
    that resumes it; the newest session is listed last.
    """
    try:
        regex = re.compile(
            re.escape(pattern) if fixed_strings else pattern,
            re.IGNORECASE if ignore_case else 0,
        )
    except re.error as e:
        raise click.BadParameter(str(e), param_hint="PATTERN")
    hits = transcripts.search(regex, tools=tools)
    if not hits:
        print("No matching sessions.", file=sys.stderr)
        sys.exit(1)
    for i, hit in enumerate(hits):
        if i:
            print()
        _print_hit(hit)


@main.command(name="list")
@click.option(
    "--for",
    "for_dir",
    metavar="DIR",
    type=_DIR,
    default=None,
    help="show only the containers for DIR",
)
@click.pass_obj
def list_(conn: lxd.Lxd, for_dir: str | None) -> None:
    """List aiab containers with their source dir and mounts."""
    states = conn.instances()
    if for_dir:
        target = _realdir(for_dir)
        wanted = {
            conn.container_for_dir(target, prefix).name
            for agent in agents.AGENT_NAMES
            for prefix in profiles.session_prefixes(agent)
        }
        names = [n for n in states if n in wanted]
    else:
        # Skip the template containers (default and alternate-release bases);
        # they hold no project mounts.
        names = [
            n
            for n in states
            if not release.is_base_container_name(n, agents.AGENT_NAMES)
        ]

    if not names:
        where = f" for {_realdir(for_dir)}" if for_dir else ""
        print(f"No aiab containers{where}.", file=sys.stderr)
        return

    for name in sorted(names):
        _print_container(conn, name, states[name])


# --------------------------------------------------------------------------
# gc
# --------------------------------------------------------------------------


@main.command()
@click.pass_obj
def gc(conn: lxd.Lxd) -> None:
    """Remove session containers whose source directories no longer exist.

    Also prunes dead entries from the recorded mounts and network policy, and
    the per-directory state dirs (with their saved setup scripts).
    """
    states = conn.instances()
    session_names = [
        n for n in states if not release.is_base_container_name(n, agents.AGENT_NAMES)
    ]

    removed = 0
    for name in sorted(session_names):
        container = conn.container(name)
        devices = container.devices()
        source_dev = None
        for dev_name, dev in devices.items():
            if dev.get("type") == "disk" and lxd.is_source_device(dev_name, name):
                source_dev = dev
                break

        if source_dev is None:
            continue

        source_dir = source_dev.get("source", "")
        if source_dir and Path(source_dir).is_dir():
            continue

        label = source_dir or "(unknown)"
        print(
            f"Removing stale container '{name}' (source: {label}) ...",
            file=sys.stderr,
        )
        _destroy_session(container)
        removed += 1
        print(f"Removed '{name}'.", file=sys.stderr)

    if removed == 0 and not states:
        print("No aiab containers found.", file=sys.stderr)
    elif removed == 0:
        print("No stale containers found.", file=sys.stderr)
    else:
        print(
            f"Removed {removed} stale container{'s' if removed != 1 else ''}.",
            file=sys.stderr,
        )

    for kind, dirs in state.prune_stale().items():
        for d in dirs:
            print(f"Pruned {_RECORD_LABELS[kind]} for {d}", file=sys.stderr)


# --------------------------------------------------------------------------
# lxc passthrough
# --------------------------------------------------------------------------


@main.command(
    context_settings=dict(ignore_unknown_options=True, allow_interspersed_args=False),
    add_help_option=False,
)
@click.argument("rest", nargs=-1, type=click.UNPROCESSED)
@click.pass_obj
def lxc(conn: lxd.Lxd, rest: tuple[str, ...]) -> None:
    """Run lxc against the 'aiab' project (e.g. aiab lxc list)."""
    lxd.ensure_project(conn.project)
    result = subprocess.run(conn.argv(list(rest)))
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
