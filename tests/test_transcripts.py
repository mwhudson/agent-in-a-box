# Tests for aiab.transcripts and the `aiab transcript-grep` command.
#
# All tests redirect the state dirs to a tmp dir and lay out transcripts
# there by hand: Claude's JSONL files, and an opencode database with the
# columns of opencode 1.19's schema that the search reads.

import json
import re
import sqlite3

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
    home = _dir_home(tmp_path, "/home/me/proj", home_key="copilot")
    _write(home, "s1", [_user("needle")])
    assert _search("needle") == []


_OPENCODE_SCHEMA = """
CREATE TABLE session (
    id text PRIMARY KEY, parent_id text, directory text NOT NULL,
    title text NOT NULL, time_updated integer NOT NULL);
CREATE TABLE message (
    id text PRIMARY KEY, session_id text NOT NULL, data text NOT NULL);
CREATE TABLE part (
    id text PRIMARY KEY, message_id text NOT NULL, session_id text NOT NULL,
    time_created integer NOT NULL, data text NOT NULL);
"""


def _opencode_db(home, sessions):
    """sessions: {id: (parent_id, title, [(role, part), ...])}"""
    db = home / transcripts.OPENCODE_DB
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(_OPENCODE_SCHEMA)
    n = 0
    for sid, (parent, title, parts) in sessions.items():
        conn.execute(
            "INSERT INTO session VALUES (?, ?, '/work/proj', ?, 1793669906278)",
            (sid, parent, title),
        )
        for role, part in parts:
            n += 1
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?)",
                (f"m{n}", sid, json.dumps({"role": role})),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
                (f"p{n}", f"m{n}", sid, n, json.dumps(part)),
            )
    conn.commit()
    conn.close()
    return db


def _text(t, **extra):
    return {"type": "text", "text": t, **extra}


def test_finds_opencode_session(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj", home_key="opencode")
    _opencode_db(
        home,
        {
            "ses_a": (
                None,
                "Udev evaluation",
                [
                    ("user", _text("should we add udev?")),
                    ("assistant", {"type": "reasoning", "text": "udev"}),
                    ("assistant", _text("udev is fine")),
                    ("user", _text("udev file contents", synthetic=True)),
                ],
            ),
            "ses_b": (None, "Other", [("user", _text("nothing here"))]),
        },
    )
    [hit] = _search("udev")
    assert hit.agent == "opencode"
    assert hit.session_id == "ses_a"
    assert hit.title == "Udev evaluation"
    assert hit.cwd == "/work/proj"
    assert hit.count == 2
    assert [role for role, _ in hit.snippets] == ["user", "assistant"]
    assert hit.last_time == "2026-11-03T01:38:26.278Z"
    assert transcripts.resume_command(hit) == (
        "cd /home/me/proj && aiab run opencode -- --session ses_a"
    )


def test_opencode_tools_and_subagents(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj", home_key="opencode")
    tool = {
        "type": "tool",
        "tool": "bash",
        "state": {"status": "completed", "input": {"cmd": "lp 4242"}, "output": "E9"},
    }
    _opencode_db(
        home,
        {
            "ses_a": (None, "Parent", [("assistant", tool)]),
            "ses_c": ("ses_a", "Sub", [("assistant", _text("needle"))]),
        },
    )
    assert _search("4242") == []
    assert [h.session_id for h in _search("4242", tools=True)] == ["ses_a"]
    assert [h.session_id for h in _search("E9", tools=True)] == ["ses_a"]
    assert _search("needle") == []


def test_opencode_shared_home_shows_the_database(tmp_path):
    db = _opencode_db(
        tmp_path / "opencode" / "home",
        {"ses_old": (None, "Old", [("user", _text("needle"))])},
    )
    runner = click.testing.CliRunner()
    r = runner.invoke(main, ["transcript-grep", "needle"])
    assert r.exit_code == 0, r.output
    assert "/work/proj (shared opencode home)" in r.output
    assert f"file: {db} (session ses_old)" in r.output


def test_unreadable_opencode_db_is_a_warning(tmp_path):
    home = _dir_home(tmp_path, "/home/me/proj", home_key="opencode")
    db = home / transcripts.OPENCODE_DB
    db.parent.mkdir(parents=True)
    db.write_text("not a database")
    _write(_dir_home(tmp_path, "/home/me/proj"), "s1", [_user("needle")])
    runner = click.testing.CliRunner()
    r = runner.invoke(main, ["transcript-grep", "needle"])
    assert r.exit_code == 0, r.output
    assert "couldn't search" in r.output
    assert "--resume s1" in r.output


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
