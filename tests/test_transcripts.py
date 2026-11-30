# Tests for aiab.transcripts and the `aiab transcript-grep` command.
#
# All tests redirect the state dirs to a tmp dir and lay out Claude
# transcripts there by hand, in the shape Claude Code writes them.

import json
import re

import click.testing
import pytest

import aiab.state as state
from aiab import transcripts
from aiab.cli import main


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(state, "_DIRSTATE_DIR", tmp_path / "dirstate")


def _user(text, **extra):
    return {
        "type": "user",
        "message": {"role": "user", "content": text},
        "cwd": "/work/proj",
        "timestamp": "2026-11-01T10:00:00.000Z",
        **extra,
    }


def _assistant(blocks, ts="2026-11-01T10:05:00.000Z"):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": blocks},
        "timestamp": ts,
    }


def _write(home, session_id, records, project="-work-proj"):
    path = home / ".claude" / "projects" / project / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def _dir_home(tmp_path, project, home_key="claude"):
    d = tmp_path / "dirstate" / "proj-abc123"
    (d / "home" / home_key).mkdir(parents=True, exist_ok=True)
    (d / ".source").write_text(project + "\n")
    return d / "home" / home_key


def _search(pattern, **kw):
    return transcripts.search(re.compile(pattern), **kw)


def test_finds_session_in_a_directory_home(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(
        home,
        "s1",
        [
            _user("why does the frobnicator leak?"),
            _assistant([{"type": "text", "text": "The frobnicator holds a ref."}]),
            {"type": "ai-title", "aiTitle": "Frobnicator leak", "sessionId": "s1"},
        ],
    )
    _write(home, "s2", [_user("something else entirely")])

    [hit] = _search("frobnicator")
    assert hit.session_id == "s1"
    assert hit.source.project == "/home/me/proj"
    assert hit.title == "Frobnicator leak"
    assert hit.count == 2
    assert [role for role, _ in hit.snippets] == ["user", "assistant"]
    assert hit.last_time == "2026-11-01T10:05:00.000Z"
    assert transcripts.resume_command(hit) == (
        "cd /home/me/proj && aiab run claude -- --resume s1"
    )


def test_tool_traffic_only_searched_with_tools(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(
        home,
        "s1",
        [
            _user("look at the bug"),
            _assistant(
                [{"type": "tool_use", "name": "Bash", "input": {"command": "gh 4242"}}]
            ),
            _user(
                [{"type": "tool_result", "content": [{"type": "text", "text": "E9"}]}]
            ),
        ],
    )
    assert _search("4242") == []
    assert _search("E9") == []
    assert len(_search("4242", tools=True)) == 1
    assert len(_search("E9", tools=True)) == 1


def test_meta_records_and_thinking_are_skipped(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(
        home,
        "s1",
        [
            _user("<system-reminder>needle</system-reminder>", isMeta=True),
            _assistant([{"type": "thinking", "thinking": "needle"}]),
        ],
    )
    assert _search("needle") == []


def test_title_falls_back_to_first_prompt(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(home, "s1", [_user("first   prompt\nhere"), _user("needle")])
    [hit] = _search("needle")
    assert hit.title == "first prompt here"


def test_partial_last_line_is_tolerated(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    path = _write(home, "s1", [_user("needle")])
    with path.open("a") as f:
        f.write('{"type": "user", "mess')
    assert len(_search("needle")) == 1


def test_subagent_transcripts_are_left_out(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(home, "s1/subagents/agent-x", [_user("needle")])
    assert _search("needle") == []


def test_isolated_profile_resume_uses_the_profile(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj", home_key="claude@openrouter")
    _write(home, "s1", [_user("needle")])
    [hit] = _search("needle")
    assert transcripts.resume_command(hit) == (
        "cd /home/me/proj && aiab run --profile openrouter claude -- --resume s1"
    )


def test_shared_home_is_searched_but_not_resumable(tmp_path):
    _write(tmp_path / "claude" / "home", "old", [_user("needle")])
    [hit] = _search("needle")
    assert hit.source.project is None
    assert hit.cwd == "/work/proj"
    assert transcripts.resume_command(hit) is None


def test_other_agents_homes_are_ignored(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj", home_key="opencode")
    _write(home, "s1", [_user("needle")])
    assert _search("needle") == []


def test_newest_session_last(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(home, "new", [_assistant([{"type": "text", "text": "x"}], ts="2026-11-02")])
    _write(home, "old", [_assistant([{"type": "text", "text": "x"}], ts="2026-10-02")])
    assert [h.session_id for h in _search("x")] == ["old", "new"]


def test_command_output_and_exit_status(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj")
    _write(home, "s1", [_user("Needle in a (haystack)")])
    runner = click.testing.CliRunner()

    r = runner.invoke(main, ["transcript-grep", "-i", "-F", "needle in a (hay"])
    assert r.exit_code == 0, r.output
    assert "/home/me/proj  [claude]" in r.output
    assert "resume: cd /home/me/proj && aiab run claude -- --resume s1" in r.output

    r = runner.invoke(main, ["transcript-grep", "needle"])
    assert r.exit_code == 1

    r = runner.invoke(main, ["transcript-grep", "("])
    assert r.exit_code == 2
