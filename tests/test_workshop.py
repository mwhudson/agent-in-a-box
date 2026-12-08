# Tests for aiab.workshop and `aiab run --workshop`.

import functools
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from aiab import cli, lxd, state, workshop


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Redirect aiab's state and the shared agent homes to a temp dir."""
    monkeypatch.setattr(state, "_DIRSTATE_DIR", tmp_path / "dirstate")
    monkeypatch.setattr(state, "_ENV_PATH", tmp_path / "env.json")
    monkeypatch.setattr(lxd, "agent_home_dir", lambda agent: tmp_path / "homes" / agent)


@pytest.fixture
def project(tmp_path):
    d = tmp_path / "project"
    (d / "src").mkdir(parents=True)
    return d


INFO_TEMPLATE = """\
name:      dev
base:      ubuntu@24.04
project:   {project}
status:    {status}
runtime:   lxd-container
notes:     -
sdks:
  system:
    installed:  1.0  (12)
  claude-code:
    tracking:   latest/stable
    installed:  2.1.273  2026-09-24  (37)
    mounts:
      claude-config:
        host-source:      {config_source}
        workshop-target:  /home/workshop/.claude
{hooks}"""

HOOKS = """\
      git-hooks:
        host-source:      {hooks_source}
        workshop-target:  /project/.git/hooks
"""


class FakeWorkshop:
    """Stands in for the workshop CLI: records calls, serves list and info."""

    def __init__(self, project: Path, status: str | None = "Ready"):
        self.project = project
        self.status: str | None = status
        self.sdks = ["claude-code"]
        self.hooks_plug = True
        self.sources = {
            "claude-config": "~/.local/share/workshop/id/x/dev/claude-config",
            "git-hooks": "~/.local/share/workshop/id/x/dev/git-hooks",
        }
        self.calls: list[list[str]] = []
        self.registered = True
        self.name = "dev"

    def info(self) -> str:
        text = INFO_TEMPLATE.format(
            project=self.project,
            status=(self.status or "").lower(),
            config_source=self.sources["claude-config"],
            hooks=(
                HOOKS.format(hooks_source=self.sources["git-hooks"])
                if self.hooks_plug
                else ""
            ),
        )
        if "claude-code" not in self.sdks:
            text = text.split("  claude-code:")[0]
        return text

    def __call__(self, cmd, cwd=None, **kwargs):
        sub, args = cmd[1], cmd[2:]
        self.calls.append([sub, *args])
        stdout = ""
        if sub == "list" and not self.registered:
            raise subprocess.CalledProcessError(
                1, cmd, stderr="error: not a project (no workshop files found)\n"
            )
        if sub == "list":
            if self.status is not None:
                stdout = f"{self.name}     {self.status}  -\n"
        elif sub == "info":
            stdout = self.info()
        elif sub == "launch":
            self.name = args[-1]
            self.registered = True
            self.status = "Ready"
        elif sub == "start":
            self.status = "Ready"
        elif sub == "remount":
            plug = args[1].split(":")[1]
            self.sources[plug] = args[2]
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def changes(self):
        return [c for c in self.calls if c[0] not in ("list", "info")]


def make(fake: FakeWorkshop, cwd: Path) -> workshop.Workshop:
    return workshop.Workshop(
        name="dev", cwd=cwd, runner=fake, binary="workshop", echo=lambda c: None
    )


def prepare(ws, agent="claude", git_guard=True):
    sdk = workshop.agent_sdk(agent)
    info = workshop.bring_up(ws, sdk, git_guard)
    workshop.adopt_all(ws, workshop.adoptions(ws, info, agent, sdk, git_guard))
    return info


# -- parse_info --


def test_parse_info(project):
    fake = FakeWorkshop(project)
    fake.sources["git-hooks"] = "'/it''s/hooks'"
    info = workshop.parse_info(fake.info())
    assert info.project == project
    assert sorted(info.sdks) == ["claude-code", "system"]
    assert info.sdks["system"] == []
    config = info.mount("claude-code", "claude-config")
    assert config == workshop.Mount(
        sdk="claude-code",
        plug="claude-config",
        target="/home/workshop/.claude",
        host_source=Path.home() / ".local/share/workshop/id/x/dev/claude-config",
    )
    hooks = info.mount_at("/project/.git/hooks")
    assert hooks is not None and hooks.plug == "git-hooks"
    assert hooks.host_source == Path("/it's/hooks")


def test_parse_info_double_quoted_and_workshop_source():
    text = (
        'project:  "/a b/\\u00e9"\n'
        "sdks:\n"
        "  go:\n"
        "    mounts:\n"
        "      cache:\n"
        "        workshop-source:  /var/cache/go\n"
        "        workshop-target:  /home/workshop/.cache/go\n"
    )
    info = workshop.parse_info(text)
    assert info.project == Path("/a b/é")
    assert info.sdks["go"] == [
        workshop.Mount("go", "cache", "/home/workshop/.cache/go", None)
    ]


# -- bring_up / adoptions --


def test_ready_workshop_adopts_config_and_hooks(project, tmp_path):
    (project / ".git").mkdir()
    fake = FakeWorkshop(project)
    prepare(make(fake, project))
    assert fake.changes() == [
        [
            "remount",
            "--adopt",
            "dev/claude-code:claude-config",
            str(tmp_path / "homes" / "claude" / ".claude"),
        ],
        [
            "remount",
            "--adopt",
            "dev/claude-code:git-hooks",
            str(state.git_guard_dir(project) / "hooks"),
        ],
    ]
    assert (tmp_path / "homes" / "claude" / ".claude").is_dir()

    # Already pointed at the right places: nothing to do the second time.
    fake.calls.clear()
    prepare(make(fake, project))
    assert fake.changes() == []


def test_off_workshop_is_launched_and_stopped_started(project):
    fake = FakeWorkshop(project, status="Off")
    prepare(make(fake, project), git_guard=False)
    assert [c[0] for c in fake.changes()] == ["launch", "remount"]

    fake.status = "Stopped"
    fake.calls.clear()
    prepare(make(fake, project), git_guard=False)
    assert fake.changes() == [["start", "dev"]]


def test_missing_workshop_says_how_to_create(project):
    fake = FakeWorkshop(project, status=None)
    with pytest.raises(
        workshop.WorkshopError, match="workshop init dev --sdks claude-code"
    ):
        prepare(make(fake, project))
    assert fake.changes() == []


def test_missing_sdk_says_what_to_add(project):
    fake = FakeWorkshop(project)
    fake.sdks = []
    with pytest.raises(workshop.WorkshopError, match="- name: claude-code"):
        prepare(make(fake, project))
    assert fake.changes() == []


def test_missing_hooks_plug(project):
    (project / ".git").mkdir()
    fake = FakeWorkshop(project)
    fake.hooks_plug = False
    with pytest.raises(workshop.WorkshopError, match="--no-git-guard"):
        prepare(make(fake, project))
    # Without the guard, or outside a git repo, it isn't needed.
    prepare(make(fake, project), git_guard=False)
    (project / ".git").rmdir()
    prepare(make(fake, project))


def test_unsupported_agent():
    with pytest.raises(
        workshop.WorkshopError, match="no Workshop SDK is known for 'opencode'"
    ):
        workshop.agent_sdk("opencode")


def test_workshop_cwd(project):
    info = workshop.Info(project=project)
    assert workshop.workshop_cwd(info, project) == "/project"
    assert workshop.workshop_cwd(info, project / "src") == "/project/src"
    assert workshop.workshop_cwd(info, project.parent) == "/project"


def test_exec_argv(project):
    ws = make(FakeWorkshop(project), project)
    assert ws.exec_argv(
        ["claude", "-p", "hi"], {"B": "2", "A": "1"}, "/project/src"
    ) == [
        "workshop",
        "exec",
        "--cwd",
        "/project/src",
        "--env",
        "A=1",
        "--env",
        "B=2",
        "dev",
        "--",
        "claude",
        "-p",
        "hi",
    ]


def test_failed_query_reports_stderr(project):
    def runner(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, stderr="no project here\n")

    ws = workshop.Workshop(name="dev", cwd=project, runner=runner, binary="workshop")
    with pytest.raises(
        workshop.WorkshopError,
        match="workshop list --no-headers failed: no project here",
    ):
        ws.status()


# -- aiab run --workshop --


def test_run_workshop_execs_agent(project, monkeypatch):
    fake = FakeWorkshop(project)
    monkeypatch.setattr(
        cli.workshop,
        "Workshop",
        functools.partial(
            workshop.Workshop, runner=fake, binary="workshop", echo=lambda c: None
        ),
    )
    execs = []

    def execvp(file, argv):
        execs.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(cli.os, "execvp", execvp)
    state.set_env(project, "claude", "FOO", "bar")
    result = CliRunner().invoke(
        cli.main,
        [
            "run",
            "--workshop",
            "dev",
            "--for",
            str(project / "src"),
            "claude",
            "--",
            "-c",
        ],
    )
    assert result.exit_code == 0, result.output
    argv = execs[0]
    assert argv[1:4] == ["exec", "--cwd", "/project/src"]
    assert argv[4:6] == ["--env", "FOO=bar"]
    assert argv[6:8] == ["dev", "--"]
    assert argv[8] == "claude" and argv[-1] == "-c"


@pytest.mark.parametrize(
    "args", [["--add-mount", "/tmp"], ["--base", "24.04"], ["--profile", "openrouter"]]
)
def test_run_workshop_rejects_definition_options(args):
    result = CliRunner().invoke(cli.main, ["run", "--workshop", "dev", *args, "claude"])
    assert result.exit_code == 2
    assert "doesn't apply with --workshop" in result.output


# -- creating a workshop on demand --


def test_creates_workshop_outside_a_project(project, tmp_path):
    (project / ".git").mkdir()
    fake = FakeWorkshop(project)
    fake.registered, fake.status = False, None
    prepare(make(fake, project))

    defs = workshop.definitions_dir(project)
    assert [c[:3] for c in fake.changes()] == [
        ["launch", "--definitions", str(defs)],
        ["remount", "--adopt", "dev/claude-code:claude-config"],
        ["remount", "--adopt", "dev/claude-code:git-hooks"],
    ]
    text = (defs / ".workshop" / "dev.yaml").read_text()
    assert "name: dev\nbase: ubuntu@26.04\nsdks:\n  - name: claude-code\n" in text
    assert "workshop-target: /project/.git/hooks" in text
    assert sorted(p.name for p in project.iterdir()) == [".git", "src"]

    # Next time it's just there.
    fake.calls.clear()
    prepare(make(fake, project))
    assert fake.changes() == []


def test_starter_definition_without_git(project):
    fake = FakeWorkshop(project)
    fake.registered, fake.status, fake.hooks_plug = False, None, False
    prepare(make(fake, project))
    text = (workshop.definitions_dir(project) / ".workshop" / "dev.yaml").read_text()
    assert "plugs" not in text


def test_adds_workshop_to_project_aiab_created(project):
    fake = FakeWorkshop(project)
    fake.registered, fake.status = False, None
    prepare(make(fake, project), git_guard=False)

    other = make(fake, project)
    other.name = "second"
    fake.status = None  # the fake only knows one workshop
    fake.calls.clear()
    workshop.bring_up(other, workshop.agent_sdk("claude"), False)
    assert fake.changes()[0][:3] == [
        "launch",
        "--definitions",
        str(workshop.definitions_dir(project)),
    ]
    assert (workshop.definitions_dir(project) / ".workshop" / "second.yaml").is_file()


def test_unsupported_base_for_new_workshop(project):
    state.set_base(project, "25.10")
    fake = FakeWorkshop(project)
    fake.registered, fake.status = False, None
    with pytest.raises(workshop.WorkshopError, match="no ubuntu@25.10 base"):
        prepare(make(fake, project))
    assert fake.changes() == []
