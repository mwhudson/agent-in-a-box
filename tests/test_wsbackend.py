# Tests for aiab.wsbackend — driving Canonical Workshop for `aiab wrun`.

import subprocess
from pathlib import Path

import pytest

from aiab import lxd, state, wsbackend


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Redirect aiab's state and the shared agent homes to a temp dir."""
    monkeypatch.setattr(state, "_MOUNTS_PATH", tmp_path / "mounts.json")
    monkeypatch.setattr(state, "_BASE_PATH", tmp_path / "base.json")
    monkeypatch.setattr(state, "_LIMITS_PATH", tmp_path / "limits.json")
    monkeypatch.setattr(state, "_DIRSTATE_DIR", tmp_path / "dirstate")
    monkeypatch.setattr(lxd, "agent_home_dir", lambda agent: tmp_path / "homes" / agent)


class FakeWorkshop:
    """Stands in for the workshop CLI: records calls, tracks one status."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.status = "Off"

    def __call__(self, cmd, **kwargs):
        sub, args = cmd[1], cmd[6:]  # skip binary, subcommand, project flags
        self.calls.append([sub, *args])
        stdout = ""
        if sub == "list":
            stdout = "WORKSHOP  STATUS  NOTES\n"
            if self.status != "Off":
                stdout += f"claude    {self.status}  -\n"
        elif sub == "launch":
            self.status = "Stopped"
        elif sub == "start":
            self.status = "Ready"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def actions(self):
        return [c for c in self.calls if c[0] != "list"]


@pytest.fixture
def project(tmp_path):
    d = tmp_path / "project"
    d.mkdir()
    return d


def test_render_definition_with_mounts():
    plugs = [
        wsbackend.MountPlug("mount-abc", "/work/lib", Path("/src/lib"), True),
        wsbackend.MountPlug("git-hooks", "/project/.git/hooks", Path("/s/h"), False),
    ]
    text = wsbackend.render_definition(
        "claude",
        "26.04",
        {"cpu": 2, "memory": "4GiB"},
        wsbackend.AGENT_SDKS["claude"],
        plugs,
    )
    assert text == (
        "name: claude\n"
        "base: ubuntu@26.04\n"
        "cpus: 2\n"
        "memory: 4GiB\n"
        "sdks:\n"
        "  - name: claude-code\n"
        "    channel: latest/stable\n"
        "  - name: project-aiab\n"
        "    plugs:\n"
        "      mount-abc:\n"
        "        interface: mount\n"
        '        workshop-target: "/work/lib"\n'
        "        read-only: true\n"
        "      git-hooks:\n"
        "        interface: mount\n"
        '        workshop-target: "/project/.git/hooks"\n'
        "        read-only: false\n"
    )


def test_mount_plug_name_is_valid_and_stable():
    name = wsbackend.mount_plug_name("/home/me/src/Some_Dir")
    assert name == wsbackend.mount_plug_name("/home/me/src/Some_Dir")
    assert name.startswith("mount-") and name[6:].isalnum() and name.islower()


def test_git_hooks_plug_only_for_a_git_dir(project):
    assert wsbackend.mount_plugs(project, git_guard=True) == []
    (project / ".git").mkdir()
    plugs = wsbackend.mount_plugs(project, git_guard=True)
    assert [p.plug for p in plugs] == ["git-hooks"]
    assert wsbackend.mount_plugs(project, git_guard=False) == []


def test_first_run_launches_and_adopts(project, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    state.set_mount(project, lib, readonly=True)
    fake = FakeWorkshop()

    ws = wsbackend.prepare("claude", project, "26.04", True, runner=fake)

    plug = wsbackend.mount_plug_name(lib)
    assert fake.actions() == [
        ["launch", "claude"],
        ["start", "claude"],
        ["remount", "--adopt", f"claude/aiab:{plug}", str(lib)],
        [
            "remount",
            "--adopt",
            "claude/claude-code:claude-config",
            str(tmp_path / "homes" / "claude" / ".claude"),
        ],
    ]
    # Nothing is written to the project; the definitions live in aiab state.
    assert list(project.iterdir()) == []
    assert ws.defs == state.dir_state_dir(project) / "workshop"
    assert (ws.defs / ".workshop" / "claude.yaml").is_file()
    assert (ws.defs / ".workshop" / "aiab" / "sdk.yaml").is_file()


def test_rerun_without_changes_does_nothing(project):
    fake = FakeWorkshop()
    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    fake.calls.clear()

    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    assert fake.actions() == []

    # A stopped workshop is started, but nothing else happens.
    fake.status = "Stopped"
    fake.calls.clear()
    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    assert fake.actions() == [["start", "claude"]]


def test_new_mount_refreshes_and_adopts_only_it(project, tmp_path):
    fake = FakeWorkshop()
    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    fake.calls.clear()

    lib = tmp_path / "lib"
    lib.mkdir()
    state.set_mount(project, lib, readonly=False)
    wsbackend.prepare("claude", project, "26.04", True, runner=fake)

    plug = wsbackend.mount_plug_name(lib)
    assert fake.actions() == [
        ["refresh", "claude"],
        ["remount", "--adopt", f"claude/aiab:{plug}", str(lib)],
    ]


def test_relaunch_forgets_adoptions(project):
    fake = FakeWorkshop()
    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    fake.status = "Off"  # e.g. removed with `workshop remove`
    fake.calls.clear()

    wsbackend.prepare("claude", project, "26.04", True, runner=fake)
    assert [c[0] for c in fake.actions()] == ["launch", "start", "remount"]


def test_unsupported_agent(project):
    with pytest.raises(ValueError, match="no Workshop SDK is known for 'opencode'"):
        wsbackend.prepare("opencode", project, "26.04", True, runner=FakeWorkshop())


def test_exec_argv(project):
    ws = wsbackend.Workshop(work_dir=project, defs=Path("/defs"), name="claude", binary="ws")
    argv = ws.exec_argv(["claude", "-p", "hi"], {"B": "2", "A": "1"}, "/project")
    assert argv == [
        "ws",
        "exec",
        "--project",
        str(project),
        "--definitions",
        "/defs",
        "--cwd",
        "/project",
        "--env",
        "A=1",
        "--env",
        "B=2",
        "claude",
        "--",
        "claude",
        "-p",
        "hi",
    ]
