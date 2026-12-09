# Tests for the pure helper functions in aiab.cli.
#
# Only the host-side filesystem helpers are covered here; the parts that drive
# LXD (containers, devices) need a live LXD and are exercised manually.

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

import click
import click.testing

from aiab import CONTAINER_HOME
from aiab import agents, attention, cli, lxd, profiles, shellwin, state

from aiab.cli import (
    _agent_command,
    _shell_identity,
    _mv_moves_on_disk,
    _drop_stale_home_overlays,
    _guard_git_repo,
    _json_set,
    _json_unset,
    _parse_config_value,
    _private_home_mounts,
    _reseed_file,
    _reseed_tree,
    _resolve_profile,
    _session_env,
    _start_user_manager,
    _shared_home_mounts,
    _reexec_under_tmux,
    _tmux_group,
    shell,
    _tmux_group_member,
    _tmux_joined_nothing,
    _tmux_session_name,
)


class FakeContainer:
    """Records add_config_overlay calls instead of touching LXD."""

    def __init__(self, devices=None):
        self.overlays = []
        # container path -> device name, as Container.config_overlays reports.
        self._devices = dict(devices or {})
        self.removed = []

    def add_config_overlay(
        self, host_path, container_path, container_user=0, readonly=False, force=False
    ):
        self.overlays.append((host_path, container_path, readonly))

    def config_overlays(self):
        return {name: path for path, name in self._devices.items()}

    def remove_device(self, name):
        self.removed.append(name)
        return True


# ---------------------------------------------------------------------------
# _reseed_file
# ---------------------------------------------------------------------------


def test_reseed_file_creates_copy(tmp_path):
    src = tmp_path / "src"
    src.write_text("hello\n")
    dst = tmp_path / "sub" / "dst"
    _reseed_file(dst, src)
    assert dst.read_text() == "hello\n"


def test_reseed_file_overwrites_in_place(tmp_path):
    # In-place (same inode) matters: a sidecar already bind-mounted into a
    # running container must reflect the reseeded contents.
    src = tmp_path / "src"
    src.write_text("new\n")
    dst = tmp_path / "dst"
    dst.write_text("old\n")
    inode_before = dst.stat().st_ino
    _reseed_file(dst, src)
    assert dst.read_text() == "new\n"
    assert dst.stat().st_ino == inode_before


# ---------------------------------------------------------------------------
# _reseed_tree
# ---------------------------------------------------------------------------


def test_reseed_tree_mirrors_source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "pre-commit").write_text("#!/bin/sh\n")
    (src / "nested").mkdir()
    (src / "nested" / "f").write_text("x\n")

    dst = tmp_path / "dst"
    _reseed_tree(dst, src)

    assert (dst / "pre-commit").read_text() == "#!/bin/sh\n"
    assert (dst / "nested" / "f").read_text() == "x\n"


def test_reseed_tree_clears_existing_entries(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "keep").write_text("keep\n")

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "stale").write_text("stale\n")
    (dst / "stale-dir").mkdir()

    _reseed_tree(dst, src)

    assert (dst / "keep").read_text() == "keep\n"
    assert not (dst / "stale").exists()
    assert not (dst / "stale-dir").exists()


def test_reseed_tree_preserves_dst_inode(tmp_path):
    # The directory itself is preserved (only entries replaced) so a live bind
    # mount of it keeps working across a reseed.
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    inode_before = dst.stat().st_ino

    _reseed_tree(dst, src)

    assert dst.stat().st_ino == inode_before


# ---------------------------------------------------------------------------
# _guard_git_repo
# ---------------------------------------------------------------------------


def _make_repo(root, *, hooks=True, config=True):
    """Build a minimal repo dir with a real .git directory under root."""
    git = root / ".git"
    git.mkdir(parents=True)
    if hooks:
        (git / "hooks").mkdir()
        (git / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    if config:
        (git / "config").write_text("[core]\n")
    return root


def test_guard_git_repo_overlays_hooks_and_config(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    guard = tmp_path / "guard"
    container: Any = FakeContainer()

    _guard_git_repo(container, repo, "/work/repo", guard)

    # The sidecars are seeded from the host repo...
    assert (guard / "hooks" / "pre-commit").read_text() == "#!/bin/sh\n"
    assert (guard / "config").read_text() == "[core]\n"
    # ...and overlaid at the repo's container .git paths (config read-only).
    paths = {cpath: ro for _host, cpath, ro in container.overlays}
    assert paths == {
        "/work/repo/.git/hooks": False,
        "/work/repo/.git/config": True,
    }


def test_guard_git_repo_noop_without_git(tmp_path):
    repo = tmp_path / "plain"
    repo.mkdir()
    container: Any = FakeContainer()

    _guard_git_repo(container, repo, "/work/plain", tmp_path / "guard")

    assert container.overlays == []


def test_guard_git_repo_noop_for_gitfile(tmp_path):
    # A linked worktree / submodule checkout has a .git *file*, not a dir; its
    # real hooks/config live elsewhere, so we skip rather than guard the wrong
    # thing.
    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/wt\n")
    container: Any = FakeContainer()

    _guard_git_repo(container, repo, "/work/wt", tmp_path / "guard")

    assert container.overlays == []


def test_guard_git_repo_handles_missing_hooks_or_config(tmp_path):
    # Only what exists is overlaid: a repo with config but no hooks dir.
    repo = _make_repo(tmp_path / "repo", hooks=False)
    container: Any = FakeContainer()

    _guard_git_repo(container, repo, "/work/repo", tmp_path / "guard")

    cpaths = [cpath for _host, cpath, _ro in container.overlays]
    assert cpaths == ["/work/repo/.git/config"]


# ---------------------------------------------------------------------------
# _json_set / _json_unset / _parse_config_value (aiab opencode config)
# ---------------------------------------------------------------------------


def test_json_set_nested_creates_path():
    data: dict = {}
    _json_set(data, "provider.openrouter.options.apiKey", "sk-or-x")
    assert data == {"provider": {"openrouter": {"options": {"apiKey": "sk-or-x"}}}}


def test_json_set_top_level():
    data: dict = {}
    _json_set(data, "model", "anthropic/claude-sonnet-4-6")
    assert data == {"model": "anthropic/claude-sonnet-4-6"}


def test_json_set_preserves_siblings():
    data = {"provider": {"openrouter": {"options": {"apiKey": "old"}}}}
    _json_set(data, "provider.openrouter.options.baseURL", "https://x")
    assert data["provider"]["openrouter"]["options"] == {
        "apiKey": "old",
        "baseURL": "https://x",
    }


def test_json_set_overwrites_non_dict_intermediate():
    data = {"provider": "scalar"}
    _json_set(data, "provider.openrouter.apiKey", "k")
    assert data == {"provider": {"openrouter": {"apiKey": "k"}}}


def test_json_unset_removes_and_prunes_empty_parents():
    data = {"provider": {"openrouter": {"options": {"apiKey": "k"}}}}
    assert _json_unset(data, "provider.openrouter.options.apiKey") is True
    # The whole now-empty chain is pruned.
    assert data == {}


def test_json_unset_keeps_non_empty_parents():
    data = {"provider": {"openrouter": {"options": {"apiKey": "k", "x": "y"}}}}
    assert _json_unset(data, "provider.openrouter.options.apiKey") is True
    assert data == {"provider": {"openrouter": {"options": {"x": "y"}}}}


def test_json_unset_absent_key():
    data = {"model": "m"}
    assert _json_unset(data, "provider.openrouter.apiKey") is False
    assert data == {"model": "m"}


def test_json_unset_absent_top_level():
    assert _json_unset({}, "model") is False


def test_parse_config_value_json_literals():
    assert _parse_config_value("true") is True
    assert _parse_config_value("false") is False
    assert _parse_config_value("42") == 42


def test_parse_config_value_falls_back_to_string():
    # Provider keys and model ids aren't valid JSON; keep them as strings.
    assert _parse_config_value("sk-or-abc123") == "sk-or-abc123"
    assert _parse_config_value("anthropic/claude-sonnet-4-6") == (
        "anthropic/claude-sonnet-4-6"
    )


# ---------------------------------------------------------------------------
# _resolve_profile
# ---------------------------------------------------------------------------


def test_resolve_profile_none_is_none():
    assert _resolve_profile(None, "claude") is None


def test_resolve_profile_returns_builtin():
    assert _resolve_profile("openrouter", "claude") == profiles.BUILTIN["openrouter"]


def test_resolve_profile_unknown_name_exits():
    with pytest.raises(click.ClickException) as e:
        _resolve_profile("nosuch", "claude")
    assert "no profile 'nosuch'" in str(e.value)


def test_resolve_profile_wrong_agent_exits():
    # A profile scoped to another agent is an error, not a silent no-op: the
    # run would otherwise look like it had been applied.
    with pytest.raises(click.ClickException) as e:
        _resolve_profile("openrouter", "copilot")
    assert "applies to claude" in str(e.value)


# ---------------------------------------------------------------------------
# _session_env precedence
# ---------------------------------------------------------------------------


def _env_for(monkeypatch, dir_env, profile_env, agent="claude"):
    """Run _session_env with a stubbed directory env and no proxy."""
    monkeypatch.setattr(state, "get_env", lambda work_dir, agent: dir_env)
    cfg = agents.get(agent)
    return _session_env(cfg, {}, Path("/tmp/x"), agent, agent, profile_env)


def test_session_env_includes_profile_vars(monkeypatch):
    env = _env_for(monkeypatch, {}, {"ANTHROPIC_BASE_URL": "https://openrouter.ai/api"})
    assert env["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api"


def test_session_env_directory_beats_profile(monkeypatch):
    # dir > profile: a profile is a reusable default, a variable set for one
    # directory is the more specific statement.
    env = _env_for(monkeypatch, {"FOO": "from-dir"}, {"FOO": "from-profile"})
    assert env["FOO"] == "from-dir"


def test_session_env_aiab_vars_beat_both(monkeypatch):
    # HOME/PATH are managed by aiab and can't be displaced by either source.
    env = _env_for(monkeypatch, {"HOME": "/nope"}, {"HOME": "/also-nope"})
    assert env["HOME"] == CONTAINER_HOME


def test_session_env_says_where_a_plugin_reports_a_wait(monkeypatch):
    # opencode's plugin is one file serving every session, so which file to
    # write is the session's to say (see aiab.attention).
    env = _env_for(monkeypatch, {}, {}, agent="opencode")
    assert env[attention.ENV_VAR] == "/aiab/attention/opencode"


def test_session_env_leaves_hook_agents_without_it(monkeypatch):
    # Claude's drop-in is generated per session and has the name in it already.
    assert attention.ENV_VAR not in _env_for(monkeypatch, {}, {})


def test_session_env_finds_the_user_session(monkeypatch):
    # The container's own user manager, not the host's runtime dir (which is
    # what the Wayland passthrough used to hand over).
    env = _env_for(monkeypatch, {"XDG_RUNTIME_DIR": "/run/user/4242"}, {})
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"


def test_start_user_manager_lingers_and_starts_it():
    class _Session:
        def exec(self, cmd, **kwargs):
            self.cmd = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

    s = _Session()
    container: Any = s
    _start_user_manager(container)
    script = s.cmd[2]
    assert "touch /var/lib/systemd/linger/ubuntu" in script
    assert script.endswith("systemctl start user@1000.service")


def test_start_user_manager_failing_only_warns(capsys):
    class _Session:
        def exec(self, cmd, **kwargs):
            assert kwargs["check"] is False
            return subprocess.CompletedProcess(cmd, 1, "", "no systemd here")

    container: Any = _Session()
    _start_user_manager(container)
    assert "no systemd here" in capsys.readouterr().err


def test_session_env_points_clipboard_agents_at_wl_copy(monkeypatch):
    # Claude Code only copies through wl-copy when WAYLAND_DISPLAY is set; the
    # shims behind it (aiab.bridge) don't need a compositor, so any name will
    # do — and a directory's recorded value can't take it away.
    env = _env_for(monkeypatch, {"WAYLAND_DISPLAY": "wayland-1"}, {})
    assert env["WAYLAND_DISPLAY"] == "aiab-bridge"


# ---------------------------------------------------------------------------
# _agent_command
# ---------------------------------------------------------------------------


def test_agent_command_runs_the_agent_with_args():
    cfg = agents.get("claude")
    assert _agent_command(cfg, ("-c", "echo hi"), shell=False) == [
        cfg.command,
        *cfg.extra_args,
        "-c",
        "echo hi",
    ]


def test_agent_command_shell_with_no_args():
    cfg = agents.get("claude")
    assert _agent_command(cfg, (), shell=True) == ["bash", "-l"]


def test_agent_command_shell_rejects_agent_args():
    # --shell can't pass agent_args through to bash, so it errors instead of
    # silently dropping them.
    cfg = agents.get("claude")
    with pytest.raises(click.UsageError):
        _agent_command(cfg, ("-c", "echo hi"), shell=True)


# ---------------------------------------------------------------------------
# _agent_containers
# ---------------------------------------------------------------------------


def test_agent_containers_yields_isolated_profile_prefixes(monkeypatch, tmp_path):
    # mount/unmount must reach isolated-profile session containers (e.g.
    # claude-openrouter-<slug>), not just the plain agent ones — otherwise
    # unmount can never remove a device it left on a profile container.
    # Mirrors test_profiles.py's session_prefixes coverage, one level up.
    from aiab import lxd
    from aiab.cli import _agent_containers

    class _FakeContainer:
        def __init__(self, name):
            self.name = name

        def exists(self):
            return True

    requested_prefixes = []

    def fake_container_for_dir(self, path, prefix):
        requested_prefixes.append(prefix)
        return _FakeContainer(f"{prefix}-slug")

    monkeypatch.setattr(lxd.Lxd, "container_for_dir", fake_container_for_dir)

    conn = lxd.Lxd("aiab")
    result = list(_agent_containers(conn, tmp_path))

    prefixes = [prefix for _agent, prefix, _container in result]
    assert "claude" in prefixes
    assert "claude-openrouter" in prefixes  # the built-in isolated profile
    assert prefixes == requested_prefixes
    # An isolated profile's prefix doesn't name its agent, so the agent is
    # yielded alongside it (aiab mv needs it to ask about background sessions).
    assert ("claude", "claude-openrouter") in [
        (agent, prefix) for agent, prefix, _container in result
    ]


def test_agent_containers_skips_containers_that_dont_exist(monkeypatch, tmp_path):
    from aiab import lxd
    from aiab.cli import _agent_containers

    class _MissingContainer:
        name = "irrelevant"

        def exists(self):
            return False

    monkeypatch.setattr(
        lxd.Lxd, "container_for_dir", lambda self, path, prefix: _MissingContainer()
    )

    conn = lxd.Lxd("aiab")
    assert list(_agent_containers(conn, tmp_path)) == []


# ---------------------------------------------------------------------------
# tmux session naming
# ---------------------------------------------------------------------------


def test_tmux_group_is_named_for_the_container():
    # The container is the thing two runs share, so it keys the group; a
    # different agent or isolated profile is a different container, and so a
    # different group.
    assert _tmux_group("claude-proj-abc123") == "aiab-claude-proj-abc123"
    assert _tmux_group("claude-openrouter-proj-abc123") != _tmux_group(
        "claude-proj-abc123"
    )


def test_tmux_group_member_finds_the_lone_first_session():
    # The first run's session carries the group name but reports no group of
    # its own until a second session joins it.
    sessions = [("aiab-claude-proj", ""), ("unrelated", "")]
    assert _tmux_group_member("aiab-claude-proj", sessions) == "aiab-claude-proj"


def test_tmux_group_member_finds_a_generated_member():
    # The run that started the group may be gone; any surviving member is a
    # valid join target, and joining via it preserves the group name.
    sessions = [("aiab-claude-proj-3", "aiab-claude-proj")]
    assert _tmux_group_member("aiab-claude-proj", sessions) == "aiab-claude-proj-3"


def test_tmux_group_member_ignores_other_groups():
    sessions = [("aiab-opencode-proj", "aiab-opencode-proj"), ("mine", "")]
    assert _tmux_group_member("aiab-claude-proj", sessions) is None


def test_tmux_group_member_ignores_a_same_named_group_field_only_match():
    # A session whose *name* matches but which belongs to another group must
    # not be offered: joining it would put us in that group.
    sessions = [("aiab-claude-proj", "somebody-elses-group")]
    assert _tmux_group_member("aiab-claude-proj", sessions) is None


def test_tmux_session_name_uses_the_group_when_free():
    assert _tmux_session_name("aiab-claude-proj", set()) == "aiab-claude-proj"


def test_tmux_session_name_skips_taken_names():
    taken = {"aiab-claude-proj", "aiab-claude-proj-2", "aiab-claude-proj-3"}
    assert _tmux_session_name("aiab-claude-proj", taken) == "aiab-claude-proj-4"


def test_tmux_joined_nothing_when_every_window_is_tmuxs_own():
    # `new-session -t` does not fail on a target that has already exited: tmux
    # makes a fresh group with a default shell window, which reports no start
    # command. That is the signal there was nothing to join.
    assert _tmux_joined_nothing([""]) is True


def test_tmux_joined_nothing_false_when_a_real_window_was_shared():
    # An inherited window runs another run's wrapper script. This must stay
    # False even when that run then exits, leaving us holding its live agent
    # window — killing the session then would kill the agent.
    assert _tmux_joined_nothing(["/tmp/aiab-run-xyz.sh"]) is False
    assert _tmux_joined_nothing(["/tmp/aiab-run-xyz.sh", ""]) is False


def test_reexec_turns_focus_reporting_on_before_the_terminal_attaches(
    monkeypatch, tmp_path
):
    # tmux only asks a terminal to report focus while it is working out what
    # that terminal can do, just after it attaches — so an enable that lands
    # afterwards never reaches it, and the monitor can never tell whether you
    # are looking at a waiting agent (see aiab.focus).
    calls: list[tuple[str, ...]] = []

    def fake_run(args, **kwargs):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    # The wrapper script outlives a session that is still running, so keep the
    # temp files this makes out of /tmp.
    monkeypatch.setattr("aiab.cli.tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("aiab.cli.subprocess.run", fake_run)
    monkeypatch.setattr("aiab.cli.focus.enable", lambda: calls.append(("enable",)))
    with pytest.raises(SystemExit):
        _reexec_under_tmux("aiab-claude-proj", "claude")

    attaching = [
        i
        for i, call in enumerate(calls)
        if "new-session" in call or "attach-session" in call
    ]
    assert attaching, calls
    assert calls.index(("enable",)) < attaching[0]


def test_tmux_joined_nothing_false_when_the_window_list_is_unreadable():
    # Unknown is not "nothing to join": discarding a session we cannot see into
    # could throw away one that is sharing windows. None is a failed query; an
    # empty list means the same, since a session always has one window.
    assert _tmux_joined_nothing(None) is False
    assert _tmux_joined_nothing([]) is False


def test_reexec_runs_the_command_it_is_given_and_marks_the_pane(monkeypatch, tmp_path):
    # `aiab shell` hands its terminal to the same `aiab run --shell` a shell
    # pane runs; re-running `aiab shell` in that window would only look for a
    # shell to switch to all over again. The mark is set from inside the pane,
    # before the container starts, so a second ask finds this one — and on the
    # pane rather than the window, which break-pane would replace.
    calls: list[tuple[str, ...]] = []

    def fake_run(args, **kwargs):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("aiab.cli.tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("aiab.cli.subprocess.run", fake_run)
    monkeypatch.setattr("aiab.cli.focus.enable", lambda: True)
    with pytest.raises(SystemExit):
        _reexec_under_tmux(
            "aiab-claude-proj",
            "shell",
            inner_argv=["/usr/bin/aiab", "run", "--shell", "--no-tmux", "claude"],
            mark=("@aiab_shell", "claude-proj"),
        )

    script = next(p for p in tmp_path.iterdir() if p.name.startswith("aiab-run-"))
    body = script.read_text()
    assert "aiab run --shell --no-tmux claude" in body
    assert 'set-option -p -t "$TMUX_PANE" @aiab_shell claude-proj' in body
    # Not this invocation again: that is what the caller is avoiding.
    assert "aiab shell" not in body


def test_reexec_carries_which_workshop_to_use(monkeypatch, tmp_path):
    # tmux starts the window with its server's environment, so a session
    # started from an existing server would otherwise drive the default
    # Workshop rather than the one these name.
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("aiab.cli.tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("aiab.cli.subprocess.run", fake_run)
    monkeypatch.setattr("aiab.cli.focus.enable", lambda: True)
    monkeypatch.setenv("AIAB_WORKSHOP", "/opt/my workshop/bin/workshop")
    monkeypatch.setenv("WORKSHOP_SOCKET", "/home/me/ws/workshop.socket")
    with pytest.raises(SystemExit):
        _reexec_under_tmux("aiab-claude-proj", "claude")

    script = next(p for p in tmp_path.iterdir() if p.name.startswith("aiab-run-"))
    body = script.read_text()
    assert "export AIAB_WORKSHOP='/opt/my workshop/bin/workshop'\n" in body
    assert "export WORKSHOP_SOCKET=/home/me/ws/workshop.socket\n" in body


def test_monitor_pane_carries_which_workshop_to_use(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="%9\n", stderr="")

    monkeypatch.setattr("aiab.cli.subprocess.run", fake_run)
    monkeypatch.setenv("WORKSHOP_SOCKET", "/home/me/ws/workshop.socket")
    monkeypatch.delenv("AIAB_WORKSHOP", raising=False)
    with cli._monitor_pane(tmp_path, None, enabled=True, workshop_name="dev"):
        pass

    split = next(c for c in calls if "split-window" in c)
    argv = shlex.split(split[-1])
    assert argv[:2] == ["env", "WORKSHOP_SOCKET=/home/me/ws/workshop.socket"]
    assert "--workshop=dev" in argv


# ---------------------------------------------------------------------------
# _shell_identity
# ---------------------------------------------------------------------------


def test_shell_identity_names_the_agent_of_our_group(monkeypatch, tmp_path):
    # Asked from inside an agent's own window, `aiab shell` should not have to
    # be told which agent that is: the group is named after the container.
    container = lxd.container_name_for_dir(tmp_path, "claude")
    monkeypatch.setattr("aiab.cli._tmux_session_group", lambda: f"aiab-{container}")
    assert _shell_identity(tmp_path) == ("claude", None)


def test_shell_identity_names_an_isolated_profiles_container(monkeypatch, tmp_path):
    # claude-openrouter-<slug> is also 'claude-' plus something; only
    # comparing computed names tells it from plain claude in a directory
    # called openrouter-<...>.
    container = lxd.container_name_for_dir(tmp_path, "claude-openrouter")
    monkeypatch.setattr("aiab.cli._tmux_session_group", lambda: f"aiab-{container}")
    assert _shell_identity(tmp_path) == ("claude", "openrouter")


def test_shell_identity_is_unknown_outside_an_aiab_session(monkeypatch, tmp_path):
    monkeypatch.setattr("aiab.cli._tmux_session_group", lambda: "my-own-session")
    assert _shell_identity(tmp_path) is None


def test_shell_identity_is_unknown_for_another_directorys_group(monkeypatch, tmp_path):
    other = lxd.container_name_for_dir(tmp_path / "elsewhere", "claude")
    monkeypatch.setattr("aiab.cli._tmux_session_group", lambda: f"aiab-{other}")
    assert _shell_identity(tmp_path) is None


# ---------------------------------------------------------------------------
# aiab shell
# ---------------------------------------------------------------------------


def _invoke_shell(args):
    """Run `aiab shell` with Click's test runner."""
    return click.testing.CliRunner().invoke(shell, args)


def test_shell_switches_to_the_window_for_this_directory(monkeypatch, tmp_path):
    asked: dict[str, object] = {}

    def fake_show(work_dir, container, agent, *, as_pane=False, profile=None, **kw):
        asked.update(
            work_dir=work_dir,
            container=container,
            agent=agent,
            profile=profile,
            as_pane=as_pane,
        )
        return shellwin.Outcome(shellwin.SWITCHED, "2")

    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: "$0")
    monkeypatch.setattr("aiab.cli.shellwin.show", fake_show)
    result = _invoke_shell(["claude", f"--for={tmp_path}"])

    assert result.exit_code == 0, result.output
    assert asked["container"] == lxd.container_name_for_dir(tmp_path, "claude")
    assert asked["agent"] == "claude"
    # The default is a window of its own, not a pane in the agent's.
    assert asked["as_pane"] is False
    assert "Switched to the shell window (C-b 2)" in result.output


def test_shell_pane_asks_for_a_pane_in_this_window(monkeypatch, tmp_path):
    # The flag is how the monitor pane stays visible while you work in the
    # shell: it can only be seen from the window it is a split of.
    asked: dict[str, object] = {}

    def fake_show(work_dir, container, agent, *, as_pane=False, **kw):
        asked.update(as_pane=as_pane)
        return shellwin.Outcome(shellwin.JOINED, None)

    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: "$0")
    monkeypatch.setattr("aiab.cli.shellwin.show", fake_show)
    result = _invoke_shell(["claude", "--pane", f"--for={tmp_path}"])

    assert result.exit_code == 0, result.output
    assert asked["as_pane"] is True
    assert "Pulled the shell into this window" in result.output


def test_shell_needs_an_agent_when_the_session_cannot_say(monkeypatch, tmp_path):
    # Outside an agent's own aiab window there is nothing to infer from, and
    # guessing one of several containers would be worse than asking.
    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: "$0")
    monkeypatch.setattr("aiab.cli._shell_identity", lambda work_dir: None)
    result = _invoke_shell([f"--for={tmp_path}"])
    assert result.exit_code != 0
    assert "which agent" in result.output


def test_shell_takes_the_agent_from_the_session_it_is_in(monkeypatch, tmp_path):
    asked: dict[str, object] = {}

    def fake_show(work_dir, container, agent, *, as_pane=False, profile=None, **kw):
        asked.update(agent=agent, profile=profile, container=container)
        return shellwin.Outcome(shellwin.OPENED, "2")

    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: "$0")
    monkeypatch.setattr("aiab.cli.shellwin.show", fake_show)
    monkeypatch.setattr(
        "aiab.cli._shell_identity", lambda work_dir: ("claude", "openrouter")
    )
    result = _invoke_shell([f"--for={tmp_path}"])

    assert result.exit_code == 0, result.output
    assert (asked["agent"], asked["profile"]) == ("claude", "openrouter")
    # The isolated profile's own container, not the plain agent's.
    assert asked["container"] == lxd.container_name_for_dir(
        tmp_path, "claude-openrouter"
    )


def test_shell_outside_tmux_hands_the_terminal_to_a_window(monkeypatch, tmp_path):
    handed: dict[str, Any] = {}

    def fake_reexec(group, window, inner_argv=None, mark=None):
        handed.update(group=group, window=window, inner_argv=inner_argv, mark=mark)
        raise SystemExit(0)

    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: None)
    monkeypatch.setattr("aiab.cli._tmux_usable", lambda: True)
    monkeypatch.setattr("aiab.cli._reexec_under_tmux", fake_reexec)
    result = _invoke_shell(["claude", f"--for={tmp_path}"])

    assert result.exit_code == 0, result.output
    container = lxd.container_name_for_dir(tmp_path, "claude")
    # Into the directory's own session group, so the shell lands beside
    # whatever agents are already running for it.
    assert handed["group"] == f"aiab-{container}"
    assert handed["window"] == shellwin.WINDOW_NAME
    assert handed["mark"] == (shellwin.MARK, container)
    assert "--shell" in handed["inner_argv"]


def test_shell_without_tmux_at_all_just_runs_the_shell(monkeypatch, tmp_path):
    # No window to switch to now or later, so there is nothing to wrap: be
    # the shell session in this terminal.
    ran: dict[str, Any] = {}

    def fake_run(argv, **kwargs):
        ran["argv"] = argv
        return subprocess.CompletedProcess(argv, 3)

    monkeypatch.setattr("aiab.cli.shellwin.session", lambda: None)
    monkeypatch.setattr("aiab.cli._tmux_usable", lambda: False)
    monkeypatch.setattr("aiab.cli.subprocess.run", fake_run)
    result = _invoke_shell(["claude", f"--for={tmp_path}"])

    assert result.exit_code == 3
    assert "--no-tmux" in ran["argv"]


# ---------------------------------------------------------------------------
# _shared_home_mounts
# ---------------------------------------------------------------------------


def test_shared_home_mounts_map_onto_the_container_home(tmp_path):
    # Each shared path is laid over the directory's own home at the same
    # relative position, so the agent finds its credentials where it expects.
    mounts = _shared_home_mounts(agents.get("claude"), tmp_path)
    by_container = {c: h for h, c in mounts}
    assert f"{CONTAINER_HOME}/.claude.json" in by_container
    assert by_container[f"{CONTAINER_HOME}/.claude/.credentials.json"] == (
        tmp_path / ".claude/.credentials.json"
    )
    # The trailing slash marks a directory but doesn't reach the mount point.
    assert f"{CONTAINER_HOME}/.claude/plugins" in by_container


def test_shared_home_mounts_create_what_the_shared_home_lacks(tmp_path):
    # Both ends of a bind mount must exist, so a fresh shared home is filled in
    # rather than skipped -- skipping would send credentials to the
    # per-directory home, where the next directory wouldn't find them.
    _shared_home_mounts(agents.get("claude"), tmp_path)
    assert (tmp_path / ".claude.json").is_file()
    assert (tmp_path / ".claude/.credentials.json").is_file()
    assert (tmp_path / ".claude/plugins").is_dir()


def test_shared_home_mounts_leave_existing_content_alone(tmp_path):
    creds = tmp_path / ".claude/.credentials.json"
    creds.parent.mkdir(parents=True)
    creds.write_text('{"token": "secret"}')
    _shared_home_mounts(agents.get("claude"), tmp_path)
    assert creds.read_text() == '{"token": "secret"}'


@pytest.mark.parametrize("name", agents.AGENT_NAMES)
def test_every_agent_shares_something_and_only_under_the_home(name, tmp_path):
    # An agent with no shared paths would ask for a fresh login per directory.
    mounts = _shared_home_mounts(agents.get(name), tmp_path)
    assert mounts
    for host_path, container_path in mounts:
        assert container_path.startswith(f"{CONTAINER_HOME}/")
        assert tmp_path in host_path.parents


# ---------------------------------------------------------------------------
# _private_home_mounts
# ---------------------------------------------------------------------------


def test_copilot_shares_its_directory_not_the_files_in_it(tmp_path):
    # Copilot rewrites config.json by renaming a temp file over it, which is
    # EBUSY when config.json is itself a bind mount (issue #3). So the share
    # is the directory; the file must not be a mount point of its own.
    cfg = agents.get("copilot")
    shared = {c for _h, c in _shared_home_mounts(cfg, tmp_path)}
    assert shared == {f"{CONTAINER_HOME}/.copilot"}
    assert f"{CONTAINER_HOME}/.copilot/config.json" not in shared


def test_private_paths_come_from_the_directorys_own_home(tmp_path):
    # The point of carving these back out: session state that a shared
    # ~/.copilot would otherwise pool across every project directory.
    cfg = agents.get("copilot")
    mounts = _private_home_mounts(cfg, tmp_path)
    by_container = {c: h for h, c in mounts}
    assert by_container[f"{CONTAINER_HOME}/.copilot/session-store.db"] == (
        tmp_path / ".copilot/session-store.db"
    )
    assert (tmp_path / ".copilot/session-state").is_dir()
    assert (tmp_path / ".copilot/session-store.db").is_file()


@pytest.mark.parametrize("name", agents.AGENT_NAMES)
def test_private_paths_sit_inside_a_shared_directory(name, tmp_path):
    # A private path outside every shared directory would be mounting the
    # container's own home back onto itself -- it is already per-directory.
    cfg = agents.get(name)
    shared_dirs = [e.rstrip("/") for e in cfg.shared_paths if e.endswith("/")]
    for entry in cfg.private_paths:
        assert any(entry.startswith(d + "/") for d in shared_dirs), entry


# ---------------------------------------------------------------------------
# _drop_stale_home_overlays
# ---------------------------------------------------------------------------


def test_stale_overlay_inside_a_mounted_directory_is_dropped(tmp_path):
    # The copilot upgrade path: a container from before the move still has a
    # device for the config.json file mount, which would be layered back over
    # the new ~/.copilot directory mount and bring the EBUSY back.
    shared = tmp_path / "shared" / ".copilot"
    shared.mkdir(parents=True)
    container: Any = FakeContainer(
        {f"{CONTAINER_HOME}/.copilot/config.json": "cfg-oldfile"}
    )
    _drop_stale_home_overlays(container, [(shared, f"{CONTAINER_HOME}/.copilot")])
    assert container.removed == ["cfg-oldfile"]


def test_overlays_this_run_wants_are_kept(tmp_path):
    shared = tmp_path / "shared" / ".copilot"
    shared.mkdir(parents=True)
    instructions = tmp_path / "repo" / "copilot-instructions.md"
    instructions.parent.mkdir(parents=True)
    instructions.touch()
    wanted = [
        (shared, f"{CONTAINER_HOME}/.copilot"),
        (instructions, f"{CONTAINER_HOME}/.copilot/copilot-instructions.md"),
    ]
    container: Any = FakeContainer(
        {
            f"{CONTAINER_HOME}/.copilot": "cfg-dir",
            f"{CONTAINER_HOME}/.copilot/copilot-instructions.md": "cfg-md",
        }
    )
    _drop_stale_home_overlays(container, wanted)
    assert container.removed == []


def test_overlays_outside_the_mounted_directories_are_left_alone(tmp_path):
    # The git guard adds its own cfg-* devices under /work later in the run;
    # nothing here may touch them.
    shared = tmp_path / "shared" / ".copilot"
    shared.mkdir(parents=True)
    container: Any = FakeContainer({"/work/repo/.git/config": "cfg-gitguard"})
    _drop_stale_home_overlays(container, [(shared, f"{CONTAINER_HOME}/.copilot")])
    assert container.removed == []


# ---------------------------------------------------------------------------
# _mv_moves_on_disk
# ---------------------------------------------------------------------------


def test_mv_moves_the_directory_when_only_old_exists(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    assert _mv_moves_on_disk(old, tmp_path / "new", after=False) is True


def test_mv_follows_a_move_already_made(tmp_path):
    # The likely way in: renamed in a shell, then came looking for the repair.
    new = tmp_path / "new"
    new.mkdir()
    assert _mv_moves_on_disk(tmp_path / "old", new, after=False) is False


def test_mv_rejects_an_ambiguous_pair(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    with pytest.raises(click.UsageError, match="--after"):
        _mv_moves_on_disk(old, new, after=False)


def test_mv_after_resolves_the_ambiguous_pair(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    assert _mv_moves_on_disk(old, new, after=True) is False


def test_mv_rejects_a_pair_with_nothing_on_disk(tmp_path):
    with pytest.raises(click.UsageError, match="neither"):
        _mv_moves_on_disk(tmp_path / "old", tmp_path / "new", after=False)


def test_mv_after_needs_the_new_path_to_exist(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    with pytest.raises(click.UsageError, match="not a directory"):
        _mv_moves_on_disk(old, tmp_path / "new", after=True)


def test_mv_rejects_a_move_to_the_same_path(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    with pytest.raises(click.UsageError, match="same directory"):
        _mv_moves_on_disk(old, old, after=False)


def test_mv_will_not_move_onto_an_existing_file(tmp_path):
    # NEW existing at all is the blocker, not NEW being a directory: renaming
    # onto a file would fail, and --after onto one is incoherent.
    old = tmp_path / "old"
    old.mkdir()
    new = tmp_path / "new"
    new.write_text("in the way\n")
    with pytest.raises(click.UsageError):
        _mv_moves_on_disk(old, new, after=False)


def test_mv_rejects_a_destination_whose_parent_is_missing(tmp_path):
    # The rename would fail with ENOENT; say which path is wrong instead.
    old = tmp_path / "old"
    old.mkdir()
    with pytest.raises(click.UsageError, match="not a directory"):
        _mv_moves_on_disk(old, tmp_path / "nope" / "new", after=False)


# ---------------------------------------------------------------------------
# aiab upgrade
# ---------------------------------------------------------------------------


class _UpgradeContainer:
    """A session container for _upgrade_session: records what was done to it."""

    def __init__(self, name, *, running, masked=False, fail=False):
        self.name = name
        self.running = running
        self.masked = masked
        self.fail = fail
        self.cmds = []
        self.events = []

    def status(self):
        return "RUNNING" if self.running else "STOPPED"

    def start(self):
        self.events.append("start")
        self.running = True

    def stop(self, timeout=None):
        self.events.append("stop")
        self.running = False

    def devices(self):
        return {"eth0": {"type": "none"}} if self.masked else {}

    def mask_profile_devices(self, names):
        self.masked = True

    def unmask_profile_devices(self, names):
        self.masked = False

    def remove_device(self, name):
        return False

    def get_config(self, key):
        return ""

    def exec(self, cmd, **kwargs):
        self.cmds.append(cmd)
        if self.fail and "rhema.rs" in " ".join(cmd):
            raise subprocess.CalledProcessError(1, cmd)


class _UpgradeConn:
    def profile_nic_names(self):
        return ["eth0"]


def _conn() -> Any:
    return _UpgradeConn()


@pytest.fixture
def _upgrade_env(monkeypatch, tmp_path):
    from aiab import lifecycle, netproxy

    monkeypatch.setattr(lifecycle, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(netproxy, "PROXY_DIR", tmp_path / "proxy")
    monkeypatch.setattr(state, "_NET_PATH", tmp_path / "network.json")
    work = tmp_path / "proj"
    work.mkdir()
    # Restricted is the default; the tests that want the proxy say so.
    state.set_network_mode(work, state.MODE_OPEN)
    return work


def test_upgrade_starts_a_stopped_container_and_stops_it_again(_upgrade_env):
    from aiab.cli import _upgrade_session

    container: Any = _UpgradeContainer("rhema-proj-abc123", running=False)
    ok = _upgrade_session(_conn(), container, "rhema", _upgrade_env, False)

    assert ok
    assert container.events == ["start", "stop"]
    # Open network: no proxy, so the installer runs as it is.
    install = agents.get("rhema").upgrade_cmds[-1][1]
    assert container.cmds[-1] == install
    assert not any("dist-upgrade" in cmd for cmd in container.cmds)


def test_upgrade_leaves_a_running_container_running(_upgrade_env):
    from aiab.cli import _upgrade_session

    container: Any = _UpgradeContainer("rhema-proj-abc123", running=True)
    assert _upgrade_session(_conn(), container, "rhema", _upgrade_env, False)
    assert container.events == []


def test_upgrade_goes_through_the_upgrade_proxy_when_masked(_upgrade_env, monkeypatch):
    import contextlib

    from aiab import lifecycle
    from aiab.cli import _upgrade_session

    state.set_network_mode(_upgrade_env, state.MODE_RESTRICTED)
    served = []

    @contextlib.contextmanager
    def fake_proxy(session, work_dir, agent, profile=None):
        served.append(agent)
        yield {"HTTPS_PROXY": "http://127.0.0.1:3129"}

    monkeypatch.setattr(lifecycle, "upgrade_proxy", fake_proxy)
    container: Any = _UpgradeContainer("rhema-proj-abc123", running=False)

    assert _upgrade_session(_conn(), container, "rhema", _upgrade_env, False)
    # The NIC was masked before the start, as the next run would have it.
    assert container.masked
    assert served == ["rhema"]
    assert container.cmds[-1][:2] == ["env", "HTTPS_PROXY=http://127.0.0.1:3129"]


def test_upgrade_failure_is_reported_and_still_stops(_upgrade_env):
    from aiab.cli import _upgrade_session

    container: Any = _UpgradeContainer("rhema-proj-abc123", running=False, fail=True)
    assert not _upgrade_session(_conn(), container, "rhema", _upgrade_env, False)
    assert container.events == ["start", "stop"]


def test_all_sessions_finds_each_agents_containers_by_directory(monkeypatch, tmp_path):
    from aiab.cli import _all_sessions

    live = tmp_path / "live"
    live.mkdir()
    gone = tmp_path / "gone"
    names = {
        lxd.container_name_for_dir(live, "rhema"): live,
        lxd.container_name_for_dir(live, "claude"): live,
        lxd.container_name_for_dir(gone, "rhema"): gone,
        "rhema": None,  # the template
    }
    monkeypatch.setattr(
        "aiab.cli._session_source_dir",
        lambda container: names[container.name],
    )

    class _Conn:
        def instances(self):
            return {name: "STOPPED" for name in names}

        def container(self, name):
            return SimpleContainer(name)

    class SimpleContainer:
        def __init__(self, name):
            self.name = name

    conn: Any = _Conn()
    found = [(agent, d) for agent, d, _c in _all_sessions(conn, ("rhema",))]
    assert found == [("rhema", live)]
