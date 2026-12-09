# Tests for aiab.workshop and `aiab run --workshop`.

import asyncio
import functools
import re
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from aiab import cli, lxd, state, workshop


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Redirect all of aiab's state and the shared agent homes to a temp dir."""
    for attr in dir(state):
        if attr.startswith("_") and attr.endswith("_PATH"):
            path = getattr(state, attr)
            if isinstance(path, Path):
                monkeypatch.setattr(state, attr, tmp_path / path.name)
    monkeypatch.setattr(state, "_DIRSTATE_DIR", tmp_path / "dirstate")
    monkeypatch.setattr(lxd, "agent_home_dir", lambda agent: tmp_path / "homes" / agent)
    # Never look in the real host keyring.
    monkeypatch.setattr(workshop, "keyring_has", lambda attributes: True)


@pytest.fixture
def project(tmp_path):
    d = tmp_path / "project"
    (d / "src").mkdir(parents=True)
    return d


INFO_TEMPLATE = """\
name:      dev
base:      ubuntu@24.04
project:   {project}
{definitions}status:    {status}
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
        # Plugs the definition grafted on, besides git-hooks: plug -> target.
        self.extra: dict[str, str] = {}
        self.definitions: Path | None = None
        self.refresh_fails = False
        # Plugs (WORKSHOP/SDK:PLUG) that have been disconnected.
        self.disconnected: set[str] = set()
        # The claude-code SDK's oauth-token secret plug: whether the system
        # SDK has the slot for it, and whether they're connected.
        self.secret_plug = True
        self.secret_slot = False
        self.secret_connected = False

    def connections(self) -> str:
        plugs = ["claude-config"] + (["git-hooks"] if self.hooks_plug else [])
        plugs += sorted(self.extra)
        lines = []
        for plug in plugs:
            ref = f"{self.name}/claude-code:{plug}"
            slot = "-" if ref in self.disconnected else f"{self.name}/system:mount"
            lines.append(f"mount      {ref}  {slot}  -")
        slot = f"{self.name}/system:claude-oauth"
        if self.secret_plug:
            connected = self.secret_connected
            plug = f"{self.name}/claude-code:oauth-token"
            lines.append(f"secret  {plug}  {slot if connected else '-'}  manual")
        if self.secret_slot and not (self.secret_plug and self.secret_connected):
            lines.append(f"secret  -  {slot}  -")
        return "\n".join(lines) + "\n"

    def info(self) -> str:
        text = INFO_TEMPLATE.format(
            project=self.project,
            definitions=(
                f"definitions:  {self.definitions}\n" if self.definitions else ""
            ),
            status=(self.status or "").lower(),
            config_source=self.sources["claude-config"],
            hooks=(
                HOOKS.format(hooks_source=self.sources["git-hooks"])
                if self.hooks_plug
                else ""
            ),
        )
        for plug, target in sorted(self.extra.items()):
            source = self.sources.get(plug, f"~/.local/share/workshop/x/{plug}")
            text += (
                f"      {plug}:\n"
                f"        host-source:      {source}\n"
                f"        workshop-target:  {target}\n"
            )
        if "claude-code" not in self.sdks:
            text = text.split("  claude-code:")[0]
        return text

    def refresh(self) -> None:
        """Apply the definition's grafted plugs, as an in-place refresh."""
        from ruamel.yaml import YAML

        assert self.definitions is not None
        path = self.definitions / ".workshop" / f"{self.name}.yaml"
        data = YAML().load(path.read_text())
        self.extra = {
            plug: attrs["workshop-target"]
            for entry in data["sdks"]
            for plug, attrs in (entry.get("plugs") or {}).items()
            if plug != "git-hooks"
        }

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
            if args[0] == "--definitions":
                self.definitions = Path(args[1])
                self.secret_slot = True  # the starter definition has it
                self.refresh()
        elif sub == "connections":
            stdout = self.connections()
        elif sub == "connect":
            if args[0].endswith(":oauth-token"):
                if not (self.secret_slot and args[1] == ":claude-oauth"):
                    raise subprocess.CalledProcessError(1, cmd, stderr="no slot\n")
                self.secret_connected = True
            self.disconnected.discard(args[0])
        elif sub == "disconnect":
            self.disconnected.add(args[0])
        elif sub == "refresh":
            if self.refresh_fails:
                raise subprocess.CalledProcessError(
                    1, cmd, stderr="error: cannot refresh in place, ...\n"
                )
            if "--in-place" not in args:
                # A rebuild: the plugs come back at Workshop's own sources.
                for plug in self.sources:
                    self.sources[plug] = f"~/.local/share/workshop/x/rebuilt/{plug}"
            self.refresh()
        elif sub == "start":
            self.status = "Ready"
        elif sub == "remount":
            plug = args[1].split(":")[1]
            self.sources[plug] = args[2]
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def changes(self):
        return [c for c in self.calls if c[0] not in ("list", "info", "connections")]


def make(fake: FakeWorkshop, cwd: Path) -> workshop.Workshop:
    return workshop.Workshop(
        name="dev", cwd=cwd, runner=fake, binary="workshop", say=lambda m: None
    )


def prepare(ws, agent="claude", git_guard=True):
    sdk = workshop.agent_sdk(agent)
    info = workshop.bring_up(ws, sdk, git_guard)
    workshop.check_login(ws, sdk)
    workshop.adopt_all(ws, workshop.adoptions(ws, info, sdk, git_guard))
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


def test_ready_workshop_adopts_hooks_not_config(project, tmp_path):
    # The agent's config plug stays the workshop's own: the login comes from
    # the keyring (see check_login), not from aiab's shared home.
    (project / ".git").mkdir()
    fake = FakeWorkshop(project)
    prepare(make(fake, project))
    assert fake.changes() == [
        [
            "remount",
            "--adopt",
            "dev/claude-code:git-hooks",
            str(state.git_guard_dir(project) / "hooks"),
        ],
    ]

    # Already pointed at the right places: nothing to do the second time.
    fake.calls.clear()
    prepare(make(fake, project))
    assert fake.changes() == []


def test_off_workshop_is_launched_and_stopped_started(project):
    fake = FakeWorkshop(project, status="Off")
    prepare(make(fake, project), git_guard=False)
    assert [c[0] for c in fake.changes()] == ["launch"]

    fake.status = "Stopped"
    fake.calls.clear()
    prepare(make(fake, project), git_guard=False)
    assert fake.changes() == [["start", "dev"]]


def test_busy_workshop_is_waited_for(project, monkeypatch):
    # A refresh (from the monitor, say) makes the workshop Pending; starting
    # it then would fail with "change in progress".
    fake = FakeWorkshop(project, status="Pending")
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            fake.status = "Ready"

    monkeypatch.setattr(workshop.time, "sleep", sleep)
    said: list[str] = []
    ws = workshop.Workshop(
        name="dev", cwd=project, runner=fake, binary="workshop", say=said.append
    )
    workshop.bring_up(ws, workshop.agent_sdk("claude"), git_guard=False)
    assert len(sleeps) == 2
    assert "busy with a change" in said[0]
    assert fake.changes() == []


@pytest.mark.parametrize(
    "status, message",
    [
        ("Waiting", "refresh --continue dev"),
        ("Error", "is in error"),
        ("Unknown", "doesn't know how to"),
    ],
)
def test_workshop_needing_the_user_is_explained(project, status, message):
    fake = FakeWorkshop(project, status=status)
    with pytest.raises(workshop.WorkshopError, match=re.escape(message)):
        workshop.bring_up(make(fake, project), workshop.agent_sdk("claude"), False)
    assert fake.changes() == []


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
            workshop.Workshop, runner=fake, binary="workshop", say=lambda m: None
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
        ["connect", "dev/claude-code:oauth-token", ":claude-oauth"],
        ["remount", "--adopt", "dev/claude-code:git-hooks"],
    ]
    text = (defs / ".workshop" / "dev.yaml").read_text()
    assert "name: dev\nbase: ubuntu@26.04\nsdks:\n" in text
    assert (
        "  - name: system\n"
        "    slots:\n"
        "      claude-oauth:\n"
        "        interface: secret\n"
        "        collection: default\n"
        "        attributes:\n"
        "          service: claude-code\n"
        "  - name: claude-code\n"
    ) in text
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
    assert "plugs:" not in text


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


# -- mounts --


@pytest.fixture
def launched(project, tmp_path):
    """A workshop aiab created for the project, and the definition's path."""
    fake = FakeWorkshop(project)
    fake.registered, fake.status = False, None
    prepare(make(fake, project), git_guard=False)
    fake.calls.clear()
    path = workshop.definitions_dir(project) / ".workshop" / "dev.yaml"
    return fake, path


def test_parse_info_definitions(project):
    fake = FakeWorkshop(project)
    fake.definitions = Path("/defs")
    assert workshop.parse_info(fake.info()).definitions == Path("/defs")
    assert workshop.parse_info(FakeWorkshop(project).info()).definitions is None


def test_mount_plug_name():
    name = workshop.mount_plug_name("/home/me/src/Some_Dir.v2")
    assert name == workshop.mount_plug_name("/home/me/src/Some_Dir.v2")
    assert name.startswith("work-some-dir-v2-")
    assert name != workshop.mount_plug_name("/elsewhere/Some_Dir.v2")
    assert workshop.mount_plug_name("/x/__").startswith("work-")
    for n in (name, workshop.mount_plug_name("/x/__")):
        assert re.fullmatch(r"[a-z](?:-?[a-z0-9])*", n), n


def test_add_mount_applies_in_place(launched, tmp_path):
    fake, path = launched
    lib = tmp_path / "lib"
    lib.mkdir()
    plug = workshop.mount_plug_name(lib)

    workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)

    assert fake.changes() == [
        ["refresh", "--in-place", "dev"],
        ["remount", "--adopt", f"dev/claude-code:{plug}", str(lib)],
    ]
    text = path.read_text()
    assert f"      {plug}:  # aiab mount {lib}\n" in text
    assert "        workshop-target: /work/lib\n        read-only: true\n" in text
    assert text.startswith("# Created by `aiab run --workshop`.")

    # Again: nothing to do.
    fake.calls.clear()
    workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)
    assert fake.changes() == []


def test_changing_mount_mode_is_left_to_the_user(launched, tmp_path):
    fake, path = launched
    lib = tmp_path / "lib"
    lib.mkdir()
    workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)
    fake.calls.clear()

    said: list[str] = []
    ws = make(fake, fake.project)
    ws.say = said.append
    workshop.add_mounts(ws, [lib], readonly=False)

    assert fake.changes() == []
    assert "read-only: false" in path.read_text()
    assert "run `workshop refresh dev` when that's OK" in said[-1]


def test_add_mount_restores_definition_if_it_would_rebuild(launched, tmp_path):
    fake, path = launched
    before = path.read_text()
    fake.refresh_fails = True
    lib = tmp_path / "lib"
    lib.mkdir()
    with pytest.raises(workshop.WorkshopError, match="back as it was"):
        workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)
    assert path.read_text() == before
    assert [c[0] for c in fake.changes()] == ["refresh"]


def test_add_mount_to_workshop_not_launched(launched, tmp_path):
    fake, path = launched
    fake.status = "Off"
    lib = tmp_path / "lib"
    lib.mkdir()
    workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)
    assert fake.changes() == []
    assert workshop.mount_plug_name(lib) in path.read_text()

    fake.status = None
    with pytest.raises(workshop.WorkshopError, match="no workshop 'dev'"):
        workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)


def test_remove_mount_only_edits(launched, tmp_path):
    fake, path = launched
    lib = tmp_path / "lib"
    lib.mkdir()
    workshop.add_mounts(make(fake, fake.project), [lib], readonly=True)
    fake.calls.clear()

    workshop.remove_mounts(make(fake, fake.project), [lib])
    assert fake.changes() == []
    assert workshop.mount_plug_name(lib) not in path.read_text()


def test_recorded_mounts_go_in_starter_and_are_adopted(project, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    state.set_mount(project, lib, readonly=True)
    fake = FakeWorkshop(project)
    fake.registered, fake.status = False, None
    prepare(make(fake, project), git_guard=False)

    plug = workshop.mount_plug_name(lib)
    assert ["remount", "--adopt", f"dev/claude-code:{plug}", str(lib)] in fake.changes()


def test_recorded_mount_missing_from_definition_is_noted(project, tmp_path):
    fake = FakeWorkshop(project)
    lib = tmp_path / "lib"
    lib.mkdir()
    state.set_mount(project, lib, readonly=True)
    said: list[str] = []
    ws = make(fake, project)
    ws.say = said.append
    prepare(ws, git_guard=False)
    assert any(f"aiab mount --workshop dev {lib}" in m for m in said)


def test_remembered_workshops(project):
    assert workshop.remembered_workshops(project) == []
    workshop.remember_workshop(project, "dev")
    workshop.remember_workshop(project, "dev")
    workshop.remember_workshop(project, "other")
    assert workshop.remembered_workshops(project) == ["dev", "other"]


def test_aiab_mount_changes_remembered_workshops(launched, tmp_path, monkeypatch):
    fake, path = launched
    workshop.remember_workshop(fake.project, "dev")
    monkeypatch.setattr(
        cli.workshop,
        "Workshop",
        functools.partial(
            workshop.Workshop, runner=fake, binary="workshop", say=lambda m: None
        ),
    )
    monkeypatch.setattr(cli, "_agent_containers", lambda conn, target: [])
    lib = tmp_path / "lib"
    lib.mkdir()

    result = CliRunner().invoke(
        cli.main, ["mount", "--for", str(fake.project), "--rw", str(lib)]
    )
    assert result.exit_code == 0, result.output
    assert workshop.mount_plug_name(lib) in path.read_text()
    assert state.get_mounts(fake.project) == [{"source": str(lib), "readonly": False}]

    result = CliRunner().invoke(
        cli.main, ["unmount", "--for", str(fake.project), str(lib)]
    )
    assert result.exit_code == 0, result.output
    assert workshop.mount_plug_name(lib) not in path.read_text()


# -- the agent's login, from the host keyring --


def _login_notes(fake, project):
    said: list[str] = []
    ws = workshop.Workshop(
        name="dev", cwd=project, runner=fake, binary="workshop", say=said.append
    )
    workshop.check_login(ws, workshop.agent_sdk("claude"))
    return said


def test_login_connected_and_in_keyring_says_nothing(project):
    fake = FakeWorkshop(project)
    fake.secret_slot = fake.secret_connected = True
    assert _login_notes(fake, project) == []
    assert fake.changes() == []


def test_login_not_connected_isnt_connected_by_aiab(project):
    # Only creating the workshop connects the plug: one the user
    # disconnected stays that way, with a note on how to connect it.
    fake = FakeWorkshop(project)
    fake.secret_slot = True
    [note] = _login_notes(fake, project)
    assert "isn't connected" in note
    assert "`workshop connect dev/claude-code:oauth-token :claude-oauth`" in note
    assert fake.changes() == []


def test_login_without_slot_says_what_to_add(project):
    [note] = _login_notes(FakeWorkshop(project), project)
    assert "      claude-oauth:\n        interface: secret" in note
    assert "          service: claude-code" in note
    assert "`workshop refresh dev`" in note


def test_login_missing_from_keyring_says_how_to_add_it(project, monkeypatch):
    fake = FakeWorkshop(project)
    fake.secret_slot = fake.secret_connected = True
    monkeypatch.setattr(workshop, "keyring_has", lambda attributes: False)
    [note] = _login_notes(fake, project)
    assert "workshop exec dev -- claude setup-token" in note
    assert "--collection=default service claude-code" in note

    monkeypatch.setattr(workshop, "keyring_has", lambda attributes: None)
    [note] = _login_notes(fake, project)
    assert "libsecret-tools" in note


def test_login_on_sdk_without_secret_plug(project):
    fake = FakeWorkshop(project)
    fake.secret_plug = False
    [note] = _login_notes(fake, project)
    assert "no 'oauth-token' secret plug" in note


# -- the monitor's Workshop tab --


def test_parse_connections():
    text = (
        "mount  dev/go:cache  dev/system:mount  manual\n"
        "mount  dev/go:other  -  -\n"
        "x11    -             dev/system:x11  -\n"
    )
    assert workshop.parse_connections(text) == [
        workshop.Connection("mount", "dev/go:cache", "dev/system:mount", "manual"),
        workshop.Connection("mount", "dev/go:other", ""),
        workshop.Connection("x11", "", "dev/system:x11"),
    ]
    assert [c.connected for c in workshop.parse_connections(text)] == [
        True,
        False,
        False,
    ]


def test_sdk_entries_show_what_isnt_applied(project):
    info = workshop.parse_info(FakeWorkshop(project).info())
    entries = workshop.sdk_entries([("claude-code", ""), ("go", "1.22/stable")], info)
    assert entries == [
        workshop.SdkEntry("claude-code"),
        workshop.SdkEntry("go", "1.22/stable", installed=False),
    ]
    entries = workshop.sdk_entries([], info)
    assert entries == [workshop.SdkEntry("claude-code", in_definition=False)]


DEFINITION = """\
# My workshop.
name: dev
base: ubuntu@24.04
sdks:
    -   name: claude-code  # the agent
        channel: latest/stable
"""


def test_add_and_remove_sdk_keep_the_rest(project):
    path = project / "workshop.yaml"
    path.write_text(DEFINITION)
    said: list[str] = []
    ws = workshop.Workshop(name="dev", cwd=project, say=said.append)

    workshop.add_sdk(ws, path, "go", "1.22/stable")
    assert path.read_text() == DEFINITION + (
        "    -   name: go\n        channel: 1.22/stable\n"
    )
    assert workshop.defined_sdks(path) == [
        ("claude-code", "latest/stable"),
        ("go", "1.22/stable"),
    ]
    with pytest.raises(workshop.WorkshopError, match="already has SDK 'go'"):
        workshop.add_sdk(ws, path, "go")

    workshop.remove_sdk(ws, path, "go")
    assert path.read_text() == DEFINITION
    assert "Rebuild removes it" in said[-1]
    with pytest.raises(workshop.WorkshopError, match="no SDK 'go'"):
        workshop.remove_sdk(ws, path, "go")


def test_rebuild_points_plugs_back_at_their_sources(project):
    (project / ".git" / "hooks").mkdir(parents=True)
    fake = FakeWorkshop(project, status=None)
    fake.registered = False
    ws = make(fake, project)
    prepare(ws)
    before = workshop.parse_info(fake.info())
    fake.calls.clear()

    workshop.rebuild(ws)

    assert fake.changes()[0] == ["refresh", "dev"]
    assert [c[2] for c in fake.changes()[1:]] == ["dev/claude-code:git-hooks"]
    after = workshop.parse_info(fake.info())
    assert after.mount_at("/project/.git/hooks") == before.mount_at(
        "/project/.git/hooks"
    )


def _monitor(project, monkeypatch, fake):
    monitor_tui = pytest.importorskip("aiab.monitor_tui")
    from aiab import netproxy, netwatch

    monkeypatch.setattr(netwatch, "_PENDING_BASE", project.parent / "pending")
    monkeypatch.setattr(netproxy, "PROXY_DIR", project.parent / "proxy")
    monkeypatch.setattr(
        monitor_tui.workshop,
        "Workshop",
        functools.partial(workshop.Workshop, runner=fake, binary="workshop"),
    )
    app = monitor_tui.MonitorApp(project, workshop_name="dev")
    app._containers = lambda: []
    return monitor_tui, app


async def _settle(app, pilot):
    for _ in range(3):
        await app.workers.wait_for_complete()
        await pilot.pause()


def test_monitor_has_no_workshop_tab_without_workshops(project, monkeypatch):
    monitor_tui, _ = _monitor(project, monkeypatch, FakeWorkshop(project))
    app = monitor_tui.MonitorApp(project)

    async def scenario():
        async with app.run_test():
            assert app.query_one("#tab-workshop").display is False
            assert app.query_one("#tab-domains").display is True

    asyncio.run(scenario())


def test_monitor_workshop_tab(project, monkeypatch):
    fake = FakeWorkshop(project, status=None)
    fake.registered = False
    prepare(make(fake, project))
    monitor_tui, app = _monitor(project, monkeypatch, fake)

    def shown():
        return [str(w.render()) for w in app.query("#ws-list .ws-label").results()]

    async def scenario():
        async with app.run_test() as pilot:
            assert app.query_one("#tab-workshop").display is True
            # No proxy or port scan for a workshop: those tabs are hidden,
            # and their keys do nothing.
            assert app.query_one("#tab-domains").display is False
            assert app.query_one("#tab-ports").display is False
            await pilot.press("2")
            await pilot.press("p")
            assert app._view == "network"
            await pilot.press("w")
            await _settle(app, pilot)
            assert shown() == [
                "sdk system",
                "sdk claude-code",
                "mount claude-code:claude-config → system:mount",
                "mount claude-code:git-hooks → system:mount",
                "secret claude-code:oauth-token → system:claude-oauth (manual)",
            ]

            # Disconnecting acts at once, and the row then offers Connect.
            await pilot.click("WsPlugRow .ws-disconnect")
            await _settle(app, pilot)
            assert fake.changes()[-1] == [
                "disconnect",
                "dev/claude-code:claude-config",
                "dev/system:mount",
            ]
            await pilot.click("WsPlugRow .ws-connect")
            await _settle(app, pilot)
            # To the system slot with the plug's interface.
            assert fake.changes()[-1] == [
                "connect",
                "dev/claude-code:claude-config",
                "dev/system",
            ]

            # Adding an SDK only edits the definition.
            inp = app.query_one("#ws-add-sdk", monitor_tui.Input)
            inp.focus()
            inp.value = "go 1.22/stable"
            await pilot.press("enter")
            await _settle(app, pilot)
            assert shown()[2] == "sdk go (1.22/stable) · not installed yet"
            assert fake.changes()[-1][0] == "connect"

            # Apply can't add it in place; Rebuild takes two presses.
            fake.refresh_fails = True
            await pilot.click("#ws-apply")
            await _settle(app, pilot)
            message = str(app.query_one("#ws-message").render())
            assert "Rebuild applies it" in message
            fake.refresh_fails = False
            await pilot.click("#ws-rebuild")
            await _settle(app, pilot)
            assert fake.changes()[-1][:2] == ["refresh", "--in-place"]
            assert str(app.query_one("#ws-rebuild", monitor_tui.Button).label) == (
                "Sure?"
            )
            # (A button ignores clicks while it shows the last one, 0.2s.)
            await pilot.pause(0.3)
            await pilot.click("#ws-rebuild")
            await _settle(app, pilot)
            assert ["refresh", "dev"] in fake.changes()

    asyncio.run(scenario())
