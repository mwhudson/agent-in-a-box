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
# aiab.transcripts - search agents' session transcripts across directories.
#
# Each directory's agent home lives under its state dir (see
# aiab.state.session_home_dir), so a session's transcript is filed under the
# project it was produced in. That's the right shape for an agent, which
# should only see its own project's history, and the wrong one for a person
# who remembers *what* a session was about but not *where* it ran. This module
# looks across every directory's homes at once, which only the host can do.
#
# Two agents are understood:
#
# - Claude Code writes one JSONL file per session under
#   ~/.claude/projects/<mangled cwd>/<session id>.jsonl.
# - opencode keeps every session in one SQLite database,
#   ~/.local/share/opencode/opencode.db: a session table, and each message's
#   content split into rows of a part table. Checked against opencode 1.19's
#   schema. opencode 2 adds session_message/session_input tables that were
#   empty in the only database looked at, so whether it still writes parts
#   is unconfirmed. The database is mostly an event log (a gigabyte, against
#   tens of megabytes of parts), which is never read here. It is opened
#   read-only, and may be open in a running opencode at the same time.
#
# Copilot isn't understood yet.
#
# Both agents give a subagent a session of its own (a <session id>/
# directory beside a Claude transcript, a session with a parent_id in
# opencode). Those are left out: the session that matters is the one you'd
# resume, and what a subagent found comes back to it as tool output.
#
# Homes from before per-directory homes existed (commit f173066) are still in
# the per-agent shared home, which nothing migrated, so that's searched too.
# The project directory isn't recorded for those; the session's own cwd
# (a container path) is all there is to go on.

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import sys
from datetime import datetime, timezone
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import state

# How much text either side of a match to show.
_CONTEXT = 60
# Matches shown per session; the count says how many more there were.
MAX_SNIPPETS = 3

# Where opencode keeps its database, relative to its home.
OPENCODE_DB = ".local/share/opencode/opencode.db"

# The agent flag that resumes a session by id.
_RESUME_FLAG = {"claude": "--resume", "opencode": "--session"}


@dataclass
class Source:
    """A home holding transcripts.

    project is the host directory the home belongs to, or None for an
    agent's shared home (transcripts from before per-directory homes).
    """

    home_key: str
    home: Path
    project: str | None

    @property
    def agent(self) -> str:
        return _agent_of(self.home_key)


@dataclass
class Hit:
    """A session with at least one match."""

    source: Source
    # The transcript file, or for opencode the database holding the session.
    path: Path
    session_id: str
    title: str | None
    cwd: str | None
    last_time: str | None
    count: int = 0
    # (role, snippet) for the first MAX_SNIPPETS matches.
    snippets: list[tuple[str, str]] = field(default_factory=list)

    @property
    def agent(self) -> str:
        return self.source.agent

    @property
    def profile(self) -> str | None:
        """The isolated profile the session ran under, if any."""
        _, _, profile = self.source.home_key.partition("@")
        return profile or None

    def add(self, role: str, text: str, pattern: re.Pattern[str]) -> None:
        """Count pattern's matches in text, keeping the first few as snippets."""
        for m in pattern.finditer(text):
            self.count += 1
            if len(self.snippets) < MAX_SNIPPETS:
                self.snippets.append((role, _snippet(text, m)))


def sources() -> Iterator[Source]:
    """Every home that may hold transcripts.

    Read-only: dir_state_dir() and session_home_dir() would create what they
    are asked about, so this walks the state dirs on disk instead.
    """
    dirstate = state._DIRSTATE_DIR
    if dirstate.is_dir():
        for d in sorted(dirstate.iterdir()):
            try:
                project = (d / state._SOURCE_FILE).read_text().strip() or None
            except OSError:
                project = None
            homes = d / "home"
            if not homes.is_dir():
                continue
            for home in sorted(homes.iterdir()):
                if _understood(home.name):
                    yield Source(home.name, home, project)
    # The shared homes sit beside dirstate/, one per home key (the layout
    # aiab.lxd.agent_home_dir gives them).
    if state._STATE_DIR.is_dir():
        for d in sorted(state._STATE_DIR.iterdir()):
            if _understood(d.name) and (d / "home").is_dir():
                yield Source(d.name, d / "home", None)


def _agent_of(home_key: str) -> str:
    """The agent a home key belongs to: 'claude' for 'claude@openrouter'."""
    return home_key.split("@", 1)[0]


def _understood(home_key: str) -> bool:
    # The agents whose transcripts are understood (see the module header).
    return _agent_of(home_key) in _RESUME_FLAG


def _blocks_text(content: object, tools: bool) -> Iterator[str]:
    """The searchable text in a message's content (a string or block list)."""
    if isinstance(content, str):
        yield content
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            yield str(block.get("text", ""))
        elif tools and kind == "tool_use":
            yield json.dumps(block.get("input", {}), ensure_ascii=False)
        elif tools and kind == "tool_result":
            yield from _blocks_text(block.get("content", ""), tools)


def _record_texts(record: dict, tools: bool) -> Iterator[tuple[str, str]]:
    """(role, text) pairs worth searching in one transcript record.

    By default that's what was said: the user's prompts and the agent's
    replies. Meta records (injected reminders, slash-command plumbing) are
    skipped, as is thinking. With tools, tool calls and their output are
    searched too -- which is where an issue number or an error message tends
    to turn up, at the price of a lot more noise.
    """
    kind = record.get("type")
    if kind not in ("user", "assistant") or record.get("isMeta"):
        return
    message = record.get("message")
    if not isinstance(message, dict):
        return
    for text in _blocks_text(message.get("content"), tools):
        if text:
            yield kind, text


def _snippet(text: str, m: re.Match[str]) -> str:
    start = max(0, m.start() - _CONTEXT)
    end = min(len(text), m.end() + _CONTEXT)
    s = " ".join(text[start:end].split())
    return ("…" if start else "") + s + ("…" if end < len(text) else "")


def search_claude(
    path: Path, source: Source, pattern: re.Pattern[str], tools: bool
) -> Hit | None:
    """Search one Claude transcript; a Hit if anything in it matched."""
    hit = Hit(source, path, path.stem, None, None, None)
    first_prompt = None
    try:
        f = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return None
    with f:
        for line in f:
            try:
                record = json.loads(line)
            except ValueError:
                # A session still being written can end in a partial line.
                continue
            if not isinstance(record, dict):
                continue
            if record.get("type") == "ai-title" and record.get("aiTitle"):
                hit.title = str(record["aiTitle"])
            if record.get("timestamp"):
                hit.last_time = str(record["timestamp"])
            if record.get("cwd") and hit.cwd is None:
                hit.cwd = str(record["cwd"])
            for role, text in _record_texts(record, tools):
                if role == "user" and first_prompt is None:
                    first_prompt = " ".join(text.split())[:80]
                hit.add(role, text, pattern)
    if not hit.count:
        return None
    if hit.title is None:
        hit.title = first_prompt
    return hit


def _iso_ms(ms: int | None) -> str | None:
    """An opencode timestamp (epoch ms) in the UTC ISO form Claude writes,
    so the two agents' sessions sort together."""
    if ms is None:
        return None
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{ms % 1000:03d}Z"


def _open_readonly(db: Path) -> sqlite3.Connection:
    """Open an SQLite database without writing to it.

    mode=ro still reads the write-ahead log, so it sees what a running
    opencode wrote moments ago. It can fail where the log's index can't be
    set up read-only (no -shm file and no writer to make one), so fall back to
    immutable=1, which skips the log and may miss the newest writes.
    """
    uri = db.resolve().as_uri()
    try:
        conn = sqlite3.connect(f"{uri}?mode=ro", uri=True)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return conn
    except sqlite3.Error:
        return sqlite3.connect(f"{uri}?immutable=1", uri=True)


# One row per text or tool part of a top-level session, in session order.
_OPENCODE_PARTS = """
SELECT s.id, s.title, s.directory, s.time_updated,
       json_extract(m.data, '$.role'), p.data
FROM session s
JOIN part p ON p.session_id = s.id
JOIN message m ON m.id = p.message_id
WHERE s.parent_id IS NULL
  AND json_extract(p.data, '$.type') IN ('text', 'tool')
ORDER BY s.id, p.time_created, p.id
"""


def _opencode_texts(part: dict, tools: bool) -> Iterator[str]:
    """The searchable text in one opencode part.

    Synthetic text is opencode's own (injected file contents and the like),
    not the conversation, so it's skipped like Claude's meta records.
    """
    if part.get("type") == "text":
        if not part.get("synthetic") and part.get("text"):
            yield str(part["text"])
    elif tools and part.get("type") == "tool":
        st = part.get("state")
        if not isinstance(st, dict):
            return
        if st.get("input"):
            yield json.dumps(st["input"], ensure_ascii=False)
        for key in ("output", "error"):
            if st.get(key):
                yield str(st[key])


def search_opencode(
    db: Path, source: Source, pattern: re.Pattern[str], tools: bool
) -> list[Hit]:
    """Search one opencode database; a Hit per session that matched."""
    hits: dict[str, Hit] = {}
    try:
        conn = _open_readonly(db)
        try:
            rows = conn.execute(_OPENCODE_PARTS)
            for sid, title, cwd, updated, role, data in rows:
                try:
                    part = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(part, dict):
                    continue
                for text in _opencode_texts(part, tools):
                    hit = hits.get(sid)
                    if hit is None:
                        hit = Hit(source, db, sid, title, cwd, _iso_ms(updated))
                    hit.add(str(role), text, pattern)
                    if hit.count:
                        hits[sid] = hit
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"Warning: couldn't search {db}: {e}", file=sys.stderr)
    return list(hits.values())


def search(pattern: re.Pattern[str], tools: bool = False) -> list[Hit]:
    """Every matching session, oldest first (so the newest ends up nearest
    the prompt)."""
    hits: list[Hit] = []
    for source in sources():
        if source.agent == "claude":
            for path in sorted(source.home.glob(".claude/projects/*/*.jsonl")):
                hit = search_claude(path, source, pattern, tools)
                if hit:
                    hits.append(hit)
        elif source.agent == "opencode":
            db = source.home / OPENCODE_DB
            if db.is_file():
                hits.extend(search_opencode(db, source, pattern, tools))
    hits.sort(key=lambda h: h.last_time or "")
    return hits


def resume_command(hit: Hit) -> str | None:
    """The command that resumes a session, or None if aiab can't resume it.

    A shared-home transcript isn't in any directory's home any more, so the
    agent in that directory's container won't find it.
    """
    project = hit.source.project
    if project is None:
        return None
    profile = f"--profile {hit.profile} " if hit.profile else ""
    return (
        f"cd {shlex.quote(project)} && "
        f"aiab run {profile}{hit.agent} -- "
        f"{_RESUME_FLAG[hit.agent]} {hit.session_id}"
    )
