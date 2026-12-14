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
# aiab.lxd - the LXD plumbing shared by every aiab subcommand.
#
# Two objects wrap the `lxc` CLI. Lxd is a connection scoped to one project: it
# builds project-targeted argv, manages the project, and hands out Container
# handles. Container wraps a single instance — lifecycle, exec, and device
# (mount) management. Agent provisioning (installing the agents, apt upgrades)
# lives in aiab.provision, which drives these, so this module stays a generic
# LXD wrapper that knows nothing about agents. The cli module orchestrates it
# all; the agents module supplies the per-agent data.

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from . import StrPath

# Projects we've already created or confirmed exist this process. The
# lazy-create path in run() probes/creates each project at most once.
_ensured_projects: set[str] = set()

# How the lazy-create path builds the project: sharing the default project's
# profiles and images so containers get networking/storage from the existing
# 'default' profile and don't re-download base images.
_PROJECT_CREATE_OPTS = ["-c", "features.images=false", "-c", "features.profiles=false"]


def _project_exists(project: str) -> bool:
    return (
        subprocess.run(
            ["lxc", "project", "show", project],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _create_project(project: str) -> None:
    print(
        f"Creating LXD project '{project}' "
        "(sharing default profiles and images) ...",
        file=sys.stderr,
    )
    subprocess.run(
        ["lxc", "project", "create", project, *_PROJECT_CREATE_OPTS], check=True
    )


def _project_of(cmd: list[str]) -> str | None:
    """The project an `lxc --project <p> ...` argv targets, if any."""
    return cmd[2] if len(cmd) > 2 and cmd[:2] == ["lxc", "--project"] else None


def ensure_project(project: str) -> None:
    """Create `project` now if it doesn't exist yet (idempotent, cached).

    run()'s create-on-demand is lazy on *failure* — fine for the checked `lxc`
    commands every other caller makes, since a failure there is unambiguous.
    aiab.cli's `lxc` passthrough runs arbitrary, unchecked `lxc` subcommands
    (so it can't tell "project missing" apart from any other failure) and
    streams output straight to the terminal instead of capturing it, so it
    calls this eagerly instead of going through run().
    """
    if project in _ensured_projects:
        return
    _ensured_projects.add(project)
    if not _project_exists(project):
        _create_project(project)


def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Run a checked `lxc` command, creating its project on demand.

    Project creation is lazy: rather than probing with `lxc project show` on
    every invocation, we let the first project-scoped command run and — only if
    it fails and the target project turns out not to exist — create the project
    and retry once. So the probe happens only on the rare failure path, at most
    once per project per process; the common case (project present) pays
    nothing.
    """
    try:
        return subprocess.run(cmd, check=True, **kwargs)
    except subprocess.CalledProcessError:
        project = _project_of(cmd)
        if project is None or project in _ensured_projects:
            raise
        _ensured_projects.add(project)
        if _project_exists(project):
            raise  # project is fine; the command failed for some other reason
        _create_project(project)
        return subprocess.run(cmd, check=True, **kwargs)


def agent_home_dir(agent: str) -> Path:
    """Host dir bind-mounted as the agent container's home (/home/ubuntu).

    Holds the agent's persistent config/auth between sessions. Callers that
    need to pre-seed config (e.g. a default settings file) write into here
    before launching the agent.
    """
    return Path.home() / ".local" / "share" / "aiab" / agent / "home"


def dir_slug(path: StrPath) -> str:
    """Return a stable, human-readable identifier for a directory.

    Shaped <basename>-<hash>: the basename comes first so the memorable part
    leads (and tab completion keys off it), with a short path hash appended to
    disambiguate same-named directories in different locations. Used both for
    container names (see container_name_for_dir) and for the per-directory
    state dirs in aiab.state, so the two are easy to correlate.
    """
    path = Path(path)
    h = hashlib.md5(str(path).encode()).hexdigest()[:6]
    basename = re.sub(r"[^a-z0-9]+", "-", path.name.lower()).strip("-")
    return f"{basename[:49]}-{h}"


def container_name_for_dir(path: StrPath, prefix: str) -> str:
    """Return a stable LXD container name for a directory: <prefix>-<slug>.

    dir_slug() only bounds its own length (<=56 chars); with longer prefixes
    (isolated-profile prefixes in particular, see profiles.container_prefix)
    <prefix>-<slug> can exceed LXD's 63-char name limit. So this, not
    dir_slug(), owns the total-length budget: it trims the basename portion
    of the slug as needed and leaves the trailing hash — the bit that
    disambiguates same-named directories and that is_source_device() and the
    dirstate correlation (state.py's dir_slug reuse) key off — untouched.
    """
    slug = dir_slug(path)
    basename, _, digest = slug.rpartition("-")
    budget = 63 - len(prefix) - 1  # room left for the slug after "<prefix>-"
    if len(slug) > budget:
        max_basename_len = max(0, budget - len(digest) - 1)
        basename = basename[:max_basename_len]
        slug = f"{basename}-{digest}" if basename else digest
    return f"{prefix}-{slug}"


def _device_name(path: StrPath) -> str:
    digest = hashlib.md5(os.fspath(path).encode()).hexdigest()[:8]
    return f"dir-{digest}"


def is_source_device(device_name: str, container_name: str) -> bool:
    """Return True if device_name is the source-directory device for container_name.

    Container names embed a 6-char path hash as their last component
    (see container_name_for_dir); source-directory device names are
    'dir-{md5[:8]}' of the same path (see _device_name).  The device
    hash is longer, so we do a prefix match rather than equality — both
    share the same leading 6 hex chars.
    """
    path_hash = container_name.rsplit("-", 1)[-1]
    return device_name.startswith(f"dir-{path_hash}")


class Lxd:
    """A connection to LXD scoped to a single project.

    Builds project-targeted `lxc` argv and manages the project itself; use
    container()/container_for_dir() to get Container handles. Holding the
    project on the instance (rather than in a module global) keeps it explicit
    which project a command targets.
    """

    def __init__(self, project: str) -> None:
        self.project = project
        self._extensions: set[str] | None = None

    def argv(self, args: list[str]) -> list[str]:
        """Build an `lxc --project <project> ...` argv."""
        return ["lxc", "--project", self.project, *args]

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        """Run an `lxc` command in this project (checked)."""
        return run(self.argv(args), **kwargs)

    def query(self, path: str, *, check: bool = False) -> Any:
        """GET a LXD API path in this project and return the parsed JSON.

        `lxc query` ignores the global --project flag (so this doesn't build
        its argv with argv()); the project rides in the URL as a query
        parameter instead. What comes back is the response metadata, already
        unwrapped from the API envelope.

        Returns None when the request fails, since for the main caller
        (Container.snapshot) "no such instance" is an ordinary answer rather
        than an error. Pass check=True where a failure must not be mistaken
        for an empty result — see profile_nic_names.
        """
        sep = "&" if "?" in path else "?"
        argv = ["lxc", "query", f"{path}{sep}project={self.project}"]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0 or not r.stdout.strip():
            if check:
                raise subprocess.CalledProcessError(
                    r.returncode or 1, argv, r.stdout, r.stderr
                )
            return None
        return json.loads(r.stdout)

    def patch(self, path: str, data: dict[str, Any]) -> None:
        """PATCH a LXD API path in this project with a JSON body (checked)."""
        sep = "&" if "?" in path else "?"
        run(
            [
                "lxc",
                "query",
                "-X",
                "PATCH",
                "--data",
                json.dumps(data),
                f"{path}{sep}project={self.project}",
            ],
            stdout=subprocess.DEVNULL,
        )

    def has_extension(self, name: str) -> bool:
        """True if the LXD server has API extension `name` (asked once)."""
        if self._extensions is None:
            server = self.query("/1.0") or {}
            self._extensions = set(server.get("api_extensions") or [])
        return name in self._extensions

    def container(self, name: str) -> Container:
        return Container(self, name)

    def container_for_dir(self, path: StrPath, prefix: str) -> Container:
        return Container(self, container_name_for_dir(path, prefix))

    def profile_nic_names(self, profile: str = "default") -> list[str]:
        """Return the names of the NIC devices a profile provides.

        Containers in the aiab project inherit their network from the shared
        'default' profile (the project is created with features.profiles=false,
        so the project's URL resolves to the default project's profile); these
        are the device names to mask when cutting off direct egress.

        Queried with check=True because an empty list here means "no NICs to
        mask", which would leave a restricted container's network wide open.
        A failure to read the profile must surface, not read as nothing to do.
        """
        devices = self.query(f"/1.0/profiles/{profile}", check=True).get("devices", {})
        return [n for n, d in devices.items() if d.get("type") == "nic"]

    def instances(self) -> dict[str, str]:
        """Return a {name: status} map for every instance in the project."""
        result = run(
            self.argv(["list", "--format=csv", "--columns=n,s"]),
            capture_output=True,
            text=True,
        )
        states = {}
        for line in result.stdout.splitlines():
            if line.strip():
                name, _, status = line.partition(",")
                states[name] = status
        return states


class Container:
    """A single LXD instance, addressed by name within an Lxd connection."""

    def __init__(self, lxd: Lxd, name: str) -> None:
        self.lxd = lxd
        self.name = name
        # Cached result of a single `lxc query` for this instance (status +
        # config + devices in one round-trip). _snapshot_loaded distinguishes
        # "not fetched yet" from "fetched, instance absent" (None). Mutating
        # methods call _invalidate() so the next read re-fetches the truth.
        self._snapshot: dict[str, Any] | None = None
        self._snapshot_loaded = False
        # Device changes queued but not yet sent (see device_batch): name ->
        # config, or None for a removal. None itself means no batch is open.
        self._pending: dict[str, dict[str, str] | None] | None = None
        # Queued devices to remove before re-adding, though unchanged.
        self._forced: set[str] = set()
        # Queued mounts whose parent dir to create first, as (dir, user).
        self._parents: dict[str, tuple[str, int]] = {}
        # What to tell the user once the queued changes have been applied.
        self._messages: list[str] = []

    def _argv(self, args: list[str]) -> list[str]:
        return self.lxd.argv(args)

    # -- existence / status / lifecycle --

    def snapshot(self, *, refresh: bool = False) -> dict[str, Any] | None:
        """Return this instance's full state (one cached `lxc query`).

        The parsed /1.0/instances/<name> object carries status, config and
        devices together, so existence/status/get_config/devices all read from
        it instead of each spawning their own `lxc` process. Returns None if
        the instance does not exist. Cached for the life of this handle; pass
        refresh=True (or rely on _invalidate() after a mutation) to re-fetch.
        """
        if self._snapshot_loaded and not refresh:
            return self._snapshot
        self._snapshot = self.lxd.query(f"/1.0/instances/{self.name}")
        self._snapshot_loaded = True
        return self._snapshot

    def _invalidate(self) -> None:
        """Drop the cached snapshot after a state-changing operation."""
        self._snapshot = None
        self._snapshot_loaded = False

    def exists(self) -> bool:
        return self.snapshot() is not None

    def status(self) -> str:
        """Return the instance status (e.g. RUNNING), or "" if it is absent.

        LXD's API spells the status "Running"/"Stopped"; uppercase it to match
        the `lxc list` CSV form callers compare against (== "RUNNING").
        """
        snap = self.snapshot()
        return str(snap.get("status", "")).upper() if snap else ""

    def create(self, image: str) -> None:
        run(self._argv(["init", image, self.name]))
        self._invalidate()

    def clone_from(self, base: Container) -> None:
        run(self._argv(["copy", base.name, self.name]))
        self._invalidate()

    def start(self) -> None:
        run(self._argv(["start", self.name]))
        self._invalidate()

    def stop(self, timeout: int | None = None) -> None:
        """Stop the container, optionally falling back to a forced stop.

        With a timeout, a clean shutdown that doesn't finish in time is
        followed by a forced stop. Session containers are disposable — their
        valuable state lives in bind mounts on the host — so callers that
        stop them prefer a bounded wait over hanging on a wedged guest.
        """
        self._invalidate()
        if timeout is None:
            run(self._argv(["stop", self.name]))
            return
        r = subprocess.run(self._argv(["stop", self.name, f"--timeout={timeout}"]))
        if r.returncode != 0:
            print(
                f"Clean shutdown timed out; force-stopping '{self.name}' ...",
                file=sys.stderr,
            )
            run(self._argv(["stop", self.name, "--force"]))

    def delete(self) -> None:
        run(self._argv(["delete", "--force", self.name]))
        self._invalidate()

    def rename(self, new_name: str) -> "Container":
        """Rename the container; return a new Container handle with the new name.

        The container must be stopped. Used to promote a -provisioning
        temporary container to its final name once provisioning succeeds.
        """
        run(self._argv(["rename", self.name, new_name]))
        self._invalidate()
        return Container(self.lxd, new_name)

    def set_config(self, key: str, value: str) -> None:
        # Skip the write (and its lxc round-trip) when the value is already
        # set — common on warm restarts where limits/base have not changed.
        if self.get_config(key) == value:
            return
        run(self._argv(["config", "set", self.name, key, value]))
        # Keep the cached snapshot coherent without a re-query, so a following
        # set_config (e.g. apply_limits' second key) still reads from cache.
        if self._snapshot is not None:
            self._snapshot.setdefault("config", {})[key] = value

    def apply_limits(self, cpu: int, memory: str) -> None:
        """Apply CPU and memory limits to a running or stopped container.

        Both take effect immediately on a running container.
        """
        self.set_config("limits.cpu", str(cpu))
        self.set_config("limits.memory", memory)

    def get_config(self, key: str) -> str:
        """Return a config key's value, or "" if it is unset."""
        snap = self.snapshot()
        if not snap:
            return ""
        return str(snap.get("config", {}).get(key, ""))

    def ensure_started(self, base: Container) -> None:
        """Clone from a base container if missing, then ensure it's running."""
        if not self.exists():
            print(
                f"Creating session container '{self.name}' from base ...",
                file=sys.stderr,
            )
            self.clone_from(base)
            self.start()
        elif self.status() != "RUNNING":
            print(f"Starting container '{self.name}' ...", file=sys.stderr)
            self.start()

    # -- exec --

    def exec(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        user: int | None = None,
        check: bool = True,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess:
        """Run a command in the container (non-interactive).

        Checked by default, like every other call in this module; pass
        check=False for a probe whose exit code the caller means to inspect
        itself (e.g. "is this a git repo?") rather than treat as a hard
        failure — without it callers had to reach past this method into
        _argv() and call subprocess.run() directly. cwd/user default to the
        container's own (root, image default dir) when omitted; user sets
        both --user and --group, since LXD's `exec` wants both.
        """
        argv = ["exec", self.name]
        if cwd is not None:
            argv.append(f"--cwd={cwd}")
        if user is not None:
            argv.append(f"--user={user}")
            argv.append(f"--group={user}")
        argv += ["--", *cmd]
        if check:
            return run(self._argv(argv), **kwargs)
        return subprocess.run(self._argv(argv), **kwargs)

    def run_interactive(
        self,
        cmd: list[str],
        *,
        cwd: str,
        user: int,
        group: int,
        env: dict[str, str] | None = None,
    ) -> int:
        """Run a command attached to the current terminal; return exit code.

        Unlike exec(), this inherits stdio so the agent gets a real interactive
        terminal, and it does not raise on a non-zero exit.
        """
        argv = self._argv(
            [
                "exec",
                self.name,
                f"--cwd={cwd}",
                f"--user={user}",
                f"--group={group}",
            ]
        )
        for key, value in (env or {}).items():
            argv.append(f"--env={key}={value}")
        return subprocess.run(argv + ["--"] + list(cmd)).returncode

    # -- devices (mounts) --
    #
    # Every device change goes through _set_device/_drop_device/_readd_device,
    # which queue it. Outside a device_batch() the queue is flushed straight
    # away; inside one it is flushed once, when the batch ends, so a session
    # that needs a dozen mounts costs a couple of `lxc` calls instead of
    # several per mount. That is cheap because LXD applies a PATCH's devices
    # in one go, and on a running container mounts the new disks in path
    # order, so a mount nested inside another one added in the same request
    # still lands on top of it.

    @contextlib.contextmanager
    def device_batch(self) -> Iterator[None]:
        """Collect device changes made inside the block and apply them together.

        While it is open, devices() (and everything that reads it, like
        add_device's choice of a free path) sees the queued changes as if they
        had been made. If the block raises, the queued changes are dropped
        rather than half-applied. Nested batches join the outer one.
        """
        if self._pending is not None:
            yield
            return
        self._pending = {}
        try:
            yield
            self._flush_devices()
        finally:
            self._reset_pending()

    def _reset_pending(self) -> None:
        self._pending = None
        self._forced = set()
        self._parents = {}
        self._messages = []

    def _set_device(self, name: str, config: dict[str, str], message: str = "") -> None:
        """Queue adding (or replacing) device `name` with `config`."""
        batching = self._pending is not None
        if not batching:
            self._pending = {}
        assert self._pending is not None
        self._pending[name] = config
        if message:
            self._messages.append(message)
        if not batching:
            try:
                self._flush_devices()
            finally:
                self._reset_pending()

    def _drop_device(self, name: str, message: str = "") -> None:
        """Queue removing device `name` (a no-op if it isn't there)."""
        batching = self._pending is not None
        if not batching:
            self._pending = {}
        assert self._pending is not None
        self._pending[name] = None
        self._forced.discard(name)
        self._parents.pop(name, None)
        if message:
            self._messages.append(message)
        if not batching:
            try:
                self._flush_devices()
            finally:
                self._reset_pending()

    def _readd_device(self, name: str, config: dict[str, str]) -> None:
        """Queue removing and re-adding device `name`, even if it is unchanged.

        A PATCH that names a device with the config it already has changes
        nothing, so a forced re-add is a removal first and an add after.
        """
        self._forced.add(name)
        self._set_device(name, config)

    def _flush_devices(self) -> None:
        """Apply the queued device changes: removals first, then additions."""
        pending = self._pending or {}
        current = self._local_devices()
        removals = [
            n
            for n, cfg in pending.items()
            if n in current and (cfg is None or n in self._forced)
        ]
        additions = {
            n: cfg
            for n, cfg in pending.items()
            if cfg is not None and (n in self._forced or current.get(n) != cfg)
        }
        if removals:
            self._remove_devices(removals)
        if additions:
            self._make_mountpoint_parents(self.devices(), list(additions))
            self.lxd.patch(f"/1.0/instances/{self.name}", {"devices": additions})
        if removals or additions:
            self._invalidate()
        for message in self._messages:
            print(message, file=sys.stderr)

    def _remove_devices(self, names: list[str]) -> None:
        """Remove devices: in one PATCH where LXD allows it, else one by one.

        Setting a device to null in a PATCH removes it only from LXD 6.5 on
        (the device_patch_removal API extension); older servers get a
        `config device remove` per device.
        """
        if self.lxd.has_extension("device_patch_removal"):
            self.lxd.patch(
                f"/1.0/instances/{self.name}", {"devices": {n: None for n in names}}
            )
            return
        for name in names:
            run(
                self._argv(["config", "device", "remove", self.name, name]),
                stdout=subprocess.DEVNULL,
            )

    def _make_mountpoint_parents(
        self, devices: dict[str, dict[str, str]], names: list[str]
    ) -> None:
        """Create the parent dirs of the queued mounts that asked for it.

        Left to itself, LXD creates a missing mountpoint parent as container
        root, which falls outside the idmap and shows up unreadable on the
        host. Where the parent lies inside another disk mount — the session's
        home, the work dir, a shared config dir — it is created on the host
        under that mount's source instead, which needs no container round-trip
        and works even if the outer mount is only being added in this same
        batch. Anything else falls back to one `mkdir -p` in the container per
        user, which only helps if the container is running.
        """
        in_container: dict[int, list[str]] = {}
        for name in names:
            need = self._parents.get(name)
            if need is None:
                continue
            parent, user = need
            host = _host_path_for(devices, parent, exclude=name)
            if host is not None:
                try:
                    host.mkdir(parents=True, exist_ok=True)
                    continue
                except OSError:
                    pass
            in_container.setdefault(user, []).append(parent)
        for user, dirs in in_container.items():
            self.exec(
                ["mkdir", "-p", *dirs],
                user=user,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def _local_devices(self) -> dict[str, dict[str, str]]:
        """The instance-local devices as LXD has them, without queued changes."""
        snap = self.snapshot()
        return snap.get("devices", {}) if snap else {}

    def devices(self) -> dict[str, dict[str, str]]:
        """Return the container's instance-local devices dict.

        Served from the cached snapshot (see snapshot()), so the many callers
        that check devices before deciding whether to mutate share a single
        `lxc query` instead of each running their own `config show`. Inside a
        device_batch() the changes queued so far are included.
        """
        devices = self._local_devices()
        if not self._pending:
            return devices
        merged = dict(devices)
        for name, cfg in self._pending.items():
            if cfg is None:
                merged.pop(name, None)
            else:
                merged[name] = cfg
        return merged

    def _device_paths(self) -> set[str]:
        """Return the set of container paths already occupied by disk devices."""
        return {
            dev["path"]
            for dev in self.devices().values()
            if dev.get("type") == "disk" and "path" in dev
        }

    def add_device(
        self,
        host_path: StrPath,
        work_prefix: str | None = None,
        readonly: bool = False,
    ) -> str:
        # The source is handed to lxc and compared against the strings it
        # reports in `config show`, so normalise to a plain string up front.
        host_path = os.fspath(host_path)
        name = _device_name(host_path)

        # If the device is already configured for this host path, reuse its
        # existing container path. Computing a fresh path here would see the
        # device's own mount as "occupied" and bump to a non-existent suffixed
        # path (e.g. /work/foo-2), leaving the caller with a bad cwd. Reconcile
        # the readonly flag in place if it changed (e.g. re-mounting --ro/--rw).
        devices = self.devices()
        existing = devices.get(name)
        if existing and existing.get("source") == host_path:
            container_path = existing["path"]
            current_ro = str(existing.get("readonly", "false")).lower() == "true"
            if current_ro != readonly:
                mode = "read-only" if readonly else "read-write"
                self._set_device(
                    name,
                    {**existing, "readonly": "true" if readonly else "false"},
                    f"Set {host_path} -> container:{container_path} to {mode}",
                )
            return container_path

        if work_prefix is None:
            container_path = host_path
        else:
            base = Path(host_path).name
            candidate = f"{work_prefix}/{base}"
            occupied = self._device_paths()
            if candidate in occupied:
                suffix = 2
                while f"{candidate}-{suffix}" in occupied:
                    suffix += 1
                candidate = f"{candidate}-{suffix}"
            container_path = candidate

        # Replaces any leftover device of the same name from a previous
        # crashed session.
        config = {"type": "disk", "source": host_path, "path": container_path}
        if readonly:
            config["readonly"] = "true"
        mode = " (read-only)" if readonly else ""
        self._set_device(
            name, config, f"Mounted {host_path} -> container:{container_path}{mode}"
        )
        return container_path

    def remove_dir_device(self, host_path: StrPath) -> bool:
        """Remove the dir-* mount for host_path, if present.

        Returns True if a device was removed, False if there was nothing
        mounted for that path. Used by `aiab unmount`.
        """
        name = _device_name(host_path)
        return self.remove_device(name)

    def remove_device(self, name: str) -> bool:
        """Remove a named device, if present. Return True if it was removed."""
        if name not in self.devices():
            return False
        self._drop_device(name)
        return True

    # -- network restriction --

    def mask_profile_devices(self, names: list[str]) -> None:
        """Mask profile-inherited devices with container-local 'none' devices.

        Used to detach the NIC(s) the default profile provides, cutting off
        all direct network egress. A 'none' device with the same name as a
        profile device hides it from the container.
        """
        devices = self.devices()
        for name in names:
            if devices.get(name, {}).get("type") == "none":
                continue
            self._set_device(name, {"type": "none"}, f"Masked network device '{name}'")

    def unmask_profile_devices(self, names: list[str]) -> None:
        """Undo mask_profile_devices: drop the 'none' overrides, if present."""
        devices = self.devices()
        for name in names:
            if devices.get(name, {}).get("type") == "none":
                self._drop_device(name, f"Unmasked network device '{name}'")

    def init_pid(self) -> int | None:
        """Return the container's init PID, or None if stopped or not found.

        The instance *state* endpoint carries the pid; the plain instance
        object snapshot() caches does not, so this is its own request. A
        stopped container reports pid 0, which reads as None here.
        """
        try:
            state = self.lxd.query(f"/1.0/instances/{self.name}/state") or {}
            pid = state.get("pid")
            return int(pid) if pid else None
        except (ValueError, TypeError, OSError):
            return None

    def add_proxy_device(
        self, name: str, listen: str, connect: str, bind: str = "instance"
    ) -> None:
        """Add (or refresh) a proxy device.

        bind="instance" (default): `listen` is inside the container, `connect`
        is on the host — used to expose the host-side filtering proxy at a
        fixed port inside the container.

        bind="host": `listen` is on the host, `connect` is inside the
        container — used to forward a host port into a container port so the
        host browser can reach a server the agent started.
        """
        existing = self.devices().get(name)
        if (
            existing
            and existing.get("listen") == listen
            and existing.get("connect") == connect
            and existing.get("bind", "instance") == bind
        ):
            return
        self._set_device(
            name,
            {"type": "proxy", "listen": listen, "connect": connect, "bind": bind},
        )

    def add_config_dir(self, source: StrPath, container_path: str, name: str) -> None:
        """Add a named config disk device (e.g. the agent's persistent home)."""
        self._set_device(
            name,
            {"type": "disk", "source": os.fspath(source), "path": container_path},
        )

    def set_device_source(self, device_name: str, source: StrPath) -> None:
        """Repoint an existing disk device at a new host source."""
        existing = self.devices().get(device_name)
        if existing is None:
            raise LookupError(f"'{self.name}' has no device '{device_name}'")
        self._set_device(device_name, {**existing, "source": os.fspath(source)})

    def config_overlays(self) -> dict[str, str]:
        """Map device name -> container path for the overlays we added.

        Only the 'cfg-' devices add_config_overlay owns, so callers can find
        overlays a previous version of aiab left behind (see aiab.cli's
        _drop_stale_home_overlays) without touching the dir-* working mounts.
        """
        return {
            name: props["path"]
            for name, props in self.devices().items()
            if name.startswith("cfg-") and "path" in props
        }

    def add_config_overlay(
        self,
        host_path: StrPath,
        container_path: str,
        container_user: int = 0,
        readonly: bool = False,
        force: bool = False,
    ) -> None:
        """Bind-mount a host file or directory at an explicit container path.

        Used to overlay versioned config (e.g. CLAUDE.md, commands/) onto the
        container's home, independent of the working-directory mounts, and to
        shadow the repo's .git/hooks and .git/config with per-directory
        sidecars (see aiab.cli's git guard). The device name is derived from
        container_path so the mount is idempotent across sessions, and uses a
        'cfg-' prefix to keep it distinct from the dir-* working mounts. With
        readonly=True the mount is read-only in the container.

        An already-correct device is left alone; force=True removes and re-adds
        it anyway, which on a running container remounts it. That is how a
        mount nested inside another overlay is put back on top after a restart.

        With a non-root container_user, the mountpoint's missing parent dirs
        are created as that user first (see _make_mountpoint_parents).
        """
        # host_path is handed to lxc / compared against config-show output; the
        # container_path is a path *inside* the container (always POSIX).
        host_path = os.fspath(host_path)
        name = "cfg-" + hashlib.md5(container_path.encode()).hexdigest()[:8]
        devices = self.devices()
        existing = devices.get(name)
        unchanged = bool(
            existing
            and existing.get("source") == host_path
            and existing.get("path") == container_path
            and (str(existing.get("readonly", "false")).lower() == "true") == readonly
        )
        if unchanged and not force:
            return
        parent = str(PurePosixPath(container_path).parent)
        if parent and parent != "/" and container_user != 0:
            self._parents[name] = (parent, container_user)
        config = {"type": "disk", "source": host_path, "path": container_path}
        if readonly:
            config["readonly"] = "true"
        if unchanged:
            # A forced re-add of an unchanged device says nothing the user
            # needs; it happens on every run for every nested overlay.
            assert existing is not None
            self._readd_device(name, existing)
            return
        mode = " (read-only)" if readonly else ""
        self._set_device(
            name, config, f"Overlaid {host_path} -> container:{container_path}{mode}"
        )


def _host_path_for(
    devices: dict[str, dict[str, str]], container_path: str, exclude: str
) -> Path | None:
    """The host path container_path is backed by, if it is inside a disk mount.

    Looks for the innermost writable disk device mounting a host directory at
    or above container_path (other than `exclude`, the mount being made) and
    maps container_path into its source. None when no such mount covers it.
    """
    best: tuple[str, str] | None = None
    for name, dev in devices.items():
        if name == exclude or dev.get("type") != "disk":
            continue
        mount, source = dev.get("path"), dev.get("source")
        if not mount or not source or mount == "/":
            continue
        if str(dev.get("readonly", "false")).lower() == "true":
            continue
        if container_path != mount and not container_path.startswith(mount + "/"):
            continue
        if best is None or len(mount) > len(best[0]):
            best = (mount, source)
    if best is None:
        return None
    mount, source = best
    if not Path(source).is_dir():
        return None
    rel = container_path[len(mount) :].lstrip("/")
    return Path(source) / rel if rel else Path(source)
