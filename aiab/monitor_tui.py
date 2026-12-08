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
# aiab.monitor_tui - the textual front end for `aiab monitor`.
#
# The `aiab monitor` control console (its shared network plumbing — the
# pending queue, the proxy-log tails and the decision recording — lives in
# aiab.netwatch). It is a general session control panel with five tabs,
# selected from the buttons in the header (or the 1/2/3/4/5 hotkeys):
#
#   * Network (default): proxy logs scroll in the middle, and every parked host
#     gets a row of Allow / 15m / Deny / Skip buttons above the footer, so a
#     decision is a mouse click as well as a keystroke;
#   * Domains: every domain already allowed or denied for the directory, each a
#     row whose Allow / 15m / Deny / × buttons re-decide it on the spot — so a
#     past Deny can be flipped to Allow with one click — plus an input to allow
#     a new domain up front. Writes the same aiab.state the parked-host
#     decisions do. Each row also carries what that rule has carried this
#     session, metered by the proxy (see aiab.netwatch.read_usage); the
#     header totals the same numbers for the session as a whole;
#   * Mounts: the recorded mounts for the directory, each a row with a
#     read-only/read-write toggle and a remove button, plus an input to add
#     a new one (with filesystem path completion). Edits mutate aiab.state and,
#     when a session container is around, take effect live on it — the same
#     thing `aiab mount`/`aiab unmount` do;
#   * Ports: lists TCP ports the container is listening on above the threshold
#     and prompts to forward them to the host, once they have stayed open for
#     _PORT_SETTLE seconds (so a test suite's short-lived ports go unremarked);
#   * Limits: the directory's CPU and memory limits, each editable inline with
#     a Set button. Changes are saved to aiab.state and take effect on the next
#     `aiab run` for the directory;
#   * Workshop: only when the directory has workshops (`aiab run --workshop`).
#     One workshop at a time (the name button cycles through them): its SDKs,
#     as the definition has them and as installed, and its plugs with what
#     they're connected to. Connect and Disconnect act on the workshop at once
#     (`workshop connect`/`disconnect`); adding or removing an SDK edits the
#     definition, which Apply applies in place when it can and Rebuild (pressed
#     twice, since a rebuild discards what was done inside the workshop)
#     applies regardless. Edit opens the definition in $EDITOR in a tmux
#     window. The Workshop CLI calls run in worker threads, so a slow refresh
#     doesn't freeze the pane, and each one is echoed to the log.
#
# The header also carries one button that isn't a tab: Shell (or Shift-S)
# opens, or switches to, a tmux window holding a shell in the session
# container — the same shell `aiab shell` reaches, since both go through
# aiab.shellwin. It is the pane's answer to "let me look around in there
# myself", and it sits to the right of the policy line so it doesn't read as
# a sixth view. A window means this pane is no longer on screen while you are
# in the shell; `aiab shell --pane` is the other arrangement, which brings the
# shell in here instead and leaves the monitor live beside it.
#
# Two things are also raised as desktop notifications, so that neither depends
# on this pane being looked at: a parked host, carrying the same
# Allow / 15m / Deny buttons, and an agent that has been waiting on the user
# for longer than aiab.attention.DELAY. See aiab.notify, which no-ops when
# notify-send isn't installed, aiab.attention for how a wait inside the
# container gets out to here, and aiab.focus for why looking at the terminal
# takes a waiting agent's notification back down again.
#
# Textual asks the terminal for mouse tracking itself, and tmux forwards mouse
# input to the pane, so the buttons work inside the tmux layout `aiab run` sets
# up (which also turns the tmux `mouse` option on in the sessions it creates,
# so a click lands here even while the agent pane has focus).
#
# textual is a hard requirement (>= 0.32, for RichLog and the modern app API —
# Ubuntu's python3-textual 0.1.x is too old; see docs/install.md). aiab.cli
# still imports this module lazily, so that only `aiab monitor` pays the cost
# of loading it.

from __future__ import annotations

import contextlib
import io
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.suggester import Suggester
from textual.widget import Widget
from textual.widgets import Button, Input, RichLog, Static

from . import PROJECT, WORK_PREFIX
from . import agents
from . import attention
from . import focus
from . import netproxy
from . import netwatch
from . import notify
from . import profiles
from . import shellwin
from . import state
from . import workshop
from .lxd import Container, Lxd

# Ports below this threshold are skipped when scanning the container's socket
# table — they're nearly always system services (sshd, DNS, etc.) rather than
# something the agent started.
_MIN_FORWARD_PORT = 1024

# Ports to exclude even if they're above the threshold — our own proxy port
# is always listening inside restricted containers.
_EXCLUDED_PORTS: frozenset[int] = frozenset({netproxy.PROXY_PORT})

# How long a port has to stay listening before it is offered for forwarding.
# Test suites open and close ports all the time, and a bell for a port that
# is gone again before you could get to the Ports tab is only a distraction;
# one that has been up this long is more likely a server you meant to start.
_PORT_SETTLE = 2.0

_VIEWS = ("network", "domains", "mounts", "ports", "limits", "workshop")

# The tabs a pane for a workshop session leaves out: a workshop's traffic
# doesn't go through aiab's proxy, and the port scan reads aiab's own
# containers.
_NOT_FOR_WORKSHOPS = ("domains", "ports")

# How long the Rebuild button waits for its second press.
_REBUILD_CONFIRM = 5.0

# How often the proxies' byte counters are re-read. Slower than the main
# poll: it is one file per container the directory could be running, and
# the proxy only writes them every netproxy._USAGE_FLUSH_INTERVAL anyway.
_USAGE_REFRESH = 1.0

# Notifier keys are a single namespace, and a parked host's key is the host
# itself; prefix the waiting-session ones so the two can never collide.
_ATTENTION_PREFIX = "waiting:"


@dataclass
class _Wait:
    """One waiting session, as this pane is keeping track of it.

    `armed` is when its countdown to a notification started, which is not
    always when the wait itself did: looking at a question and then away
    starts it again. `seen` is whether the window has had your attention since
    then. `done` is a wait that has had all the notification it is getting —
    see MonitorApp._check_attention for what earns that.
    """

    since: float
    armed: float
    shown: bool = False
    seen: bool = False
    done: bool = False


def _updown(counts: netwatch.HostBytes) -> str:
    """Byte counts as one compact "↑sent ↓received" string."""
    return f"↑{netwatch.format_bytes(counts.up)} ↓{netwatch.format_bytes(counts.down)}"


def _tilde(path: Path) -> str:
    """A directory as you would have typed it: `~` for the home directory.

    The header is one cropped line, and everything after the directory — the
    mode, the traffic figures — is what gets cut when the line runs out of
    pane. The path is the part with slack in it: project directories nearly
    all sit under $HOME, where this hands the rest of the line back the
    columns $HOME would have spent.

    String surgery rather than Path.relative_to, which raises rather than
    declining when the path is elsewhere, and (like aiab.state._repointed)
    needs neither end to exist.
    """
    home = str(Path.home())
    text = str(path)
    if text == home:
        return "~"
    if text.startswith(home + "/"):
        return "~" + text[len(home) :]
    return text


def _read_listening_ports(init_pid: int) -> set[int]:
    """Return ports with TCP LISTEN sockets in a container's network namespace.

    Reads /proc/<init_pid>/net/tcp and tcp6, which are scoped to the
    container's network namespace because init_pid is the container's PID 1.
    State 0A in the hex table is TCP_LISTEN; the port is the last four hex
    digits of the local_address field.
    """
    ports: set[int] = set()
    for name in ("tcp", "tcp6"):
        try:
            text = Path(f"/proc/{init_pid}/net/{name}").read_text()
        except OSError:
            continue
        for line in text.splitlines()[1:]:  # skip the header row
            parts = line.split()
            if len(parts) < 4 or parts[3] != "0A":
                continue
            try:
                port = int(parts[1].split(":")[1], 16)
            except (IndexError, ValueError):
                continue
            if port >= _MIN_FORWARD_PORT and port not in _EXCLUDED_PORTS:
                ports.add(port)
    return ports


class PendingRow(Horizontal):
    """One parked host and its decision buttons."""

    def __init__(self, host: str) -> None:
        super().__init__()
        self.host = host

    def compose(self) -> ComposeResult:
        yield Static(self.host, classes="host")
        yield Button("Allow", name=netwatch.ALLOW, classes=netwatch.ALLOW)
        yield Button("15m", name=netwatch.TEMP, classes=netwatch.TEMP)
        yield Button("Deny", name=netwatch.DENY, classes=netwatch.DENY)
        yield Button("Skip", name=netwatch.SKIP, classes=netwatch.SKIP)


class DecisionRow(Horizontal):
    """One already-decided domain and (if editable) the buttons to re-decide
    or drop it.

    Covers three scopes (see aiab.state.NetworkPolicy / get_global_network):
    this directory's all-agents rules (agent=None, editable), this
    directory's per-agent overlay (agent=<name>, editable, tagged), and the
    global policy shared by every directory (editable=False, tagged) — shown
    read-only so a rule set globally (aiab net --global) isn't invisible
    here, which would otherwise let a user conclude no rule exists and try to
    add a contradictory local one.
    """

    def __init__(
        self,
        domain: str,
        kind: str,
        expires: float | None = None,
        *,
        agent: str | None = None,
        editable: bool = True,
    ) -> None:
        super().__init__()
        self.domain = domain
        self.kind = kind  # netwatch.ALLOW or netwatch.DENY
        self.expires = expires
        self.agent = agent
        self.editable = editable
        # What this rule has carried, shown alongside it. Set before mounting
        # by whoever builds the row (compose() reads it); set_usage() keeps it
        # current afterwards.
        self.usage = netwatch.HostBytes()

    def compose(self) -> ComposeResult:
        if self.kind == netwatch.DENY:
            badge, badge_class = "denied", "badge-deny"
        elif self.expires is not None:
            badge, badge_class = "15m", "badge-allow"
        else:
            badge, badge_class = "allowed", "badge-allow"
        yield Static(self.domain, classes="domain")
        yield Static(self._usage_text(), classes="bytes")
        yield Static(badge, classes=f"badge {badge_class}")
        if self.agent:
            yield Static(f"[{self.agent}]", classes="scope-tag")
        if not self.editable:
            yield Static("(global)", classes="scope-tag scope-global")
            return
        yield Button("Allow", name=netwatch.ALLOW, classes=netwatch.ALLOW)
        yield Button("15m", name=netwatch.TEMP, classes=netwatch.TEMP)
        yield Button("Deny", name=netwatch.DENY, classes=netwatch.DENY)
        yield Button("×", name="remove", classes="remove")

    def _usage_text(self) -> str:
        """This rule's figures, or nothing until it has carried something."""
        return _updown(self.usage) if (self.usage.up or self.usage.down) else ""

    def set_usage(self, counts: netwatch.HostBytes) -> None:
        """Update what this rule has carried.

        Updated in place rather than by rebuilding the row, so a running
        transfer's figures don't fight the mouse for the buttons next to
        them — or reset the list's scroll position every second. A row that
        hasn't composed yet just keeps the value for when it does.
        """
        self.usage = counts
        with contextlib.suppress(NoMatches):
            self.query_one(".bytes", Static).update(self._usage_text())

    # Enter/Leave bubble up from the child statics and buttons, so the row sees
    # them whenever the mouse is anywhere along it. Leave fires when crossing
    # between children too, so only drop the highlight once the mouse has really
    # left the row's region (which is_mouse_over reports for the whole row).
    def on_enter(self, event: events.Enter) -> None:
        self.add_class("hovered")

    def on_leave(self, event: events.Leave) -> None:
        if not self.is_mouse_over:
            self.remove_class("hovered")


class MountRow(Horizontal):
    """One recorded mount: its path, a read-only/read-write toggle, remove."""

    def __init__(self, source: str, readonly: bool) -> None:
        super().__init__()
        self.source = source
        self.readonly = readonly

    def compose(self) -> ComposeResult:
        yield Static(self.source, classes="mount-path")
        yield Button("ro" if self.readonly else "rw", name="mode", classes="mode")
        yield Button("×", name="remove", classes="remove")


class WsSdkRow(Horizontal):
    """One SDK of the workshop shown on the Workshop tab, with a remove
    button when the definition has it."""

    def __init__(self, entry: workshop.SdkEntry) -> None:
        super().__init__()
        self.entry = entry

    def compose(self) -> ComposeResult:
        e = self.entry
        text = f"sdk {e.name}"
        if e.channel:
            text += f" ({e.channel})"
        if not e.installed:
            text += " · not installed yet"
        elif not e.in_definition:
            text += " · removed from the definition"
        yield Static(text, classes="ws-label")
        if e.in_definition:
            yield Button("×", name="remove", classes="remove")


class WsPlugRow(Horizontal):
    """One plug of the workshop: what it's connected to, and a button to
    connect or disconnect it."""

    def __init__(self, connection: workshop.Connection, name: str) -> None:
        super().__init__()
        self.connection = connection
        self.workshop_name = name

    def _short(self, endpoint: str) -> str:
        return endpoint.removeprefix(f"{self.workshop_name}/") or "-"

    def compose(self) -> ComposeResult:
        c = self.connection
        text = f"{c.interface} {self._short(c.plug)} → {self._short(c.slot)}"
        if c.notes:
            text += f" ({c.notes})"
        yield Static(text, classes="ws-label")
        if c.connected:
            yield Button("Disconnect", name="disconnect", classes="ws-disconnect")
        else:
            yield Button("Connect", name="connect", classes="ws-connect")


class PortPendingRow(Horizontal):
    """A newly detected listening port waiting for a forwarding decision."""

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port

    def compose(self) -> ComposeResult:
        yield Static(f":{self.port}", classes="port")
        yield Button("Forward", name="forward", classes="forward")
        yield Button("Ignore", name="ignore", classes="ignore")


class PortForwardRow(Horizontal):
    """A port actively forwarded from the host into the container."""

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port

    def compose(self) -> ComposeResult:
        yield Static(f"localhost:{self.port}", classes="port-label")
        yield Button("×", name="remove", classes="remove")


class LimitRow(Horizontal):
    """One resource limit field: its name, an editable value, and a Set button."""

    def __init__(self, field: str, value: str) -> None:
        super().__init__()
        self.field = field
        self._value = value

    def compose(self) -> ComposeResult:
        yield Static(self.field, classes="limit-label")
        yield Input(self._value, id=f"limit-{self.field}", classes="limit-input")
        yield Button("Set", name="set", classes="limit-set")


class PathSuggester(Suggester):
    """Inline path completion: complete an input value against the filesystem.

    Walks the directory named by the value's leading path and offers the first
    matching entry, keeping the value's original (un-expanded) prefix so the
    suggestion still starts with what the user typed — which is what textual's
    Input needs to render it as ghost text. Directories gain a trailing slash
    so a Tab/right-arrow accept leads straight into the next segment.
    """

    def __init__(self) -> None:
        # Paths are case-sensitive, and the filesystem can change under us, so
        # don't cache completions.
        super().__init__(use_cache=False, case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        if not value:
            return None
        expanded = os.path.expanduser(value)
        head, sep, tail = expanded.rpartition("/")
        directory = (head + sep) if sep else "."
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            return None
        prefix = value[: len(value) - len(tail)]  # original text before `tail`
        for name in entries:
            # Offer hidden entries only once the user has typed the leading dot.
            if name.startswith(".") and not tail.startswith("."):
                continue
            if name.startswith(tail):
                suggestion = prefix + name
                if os.path.isdir(os.path.join(directory, name)):
                    suggestion += "/"
                return suggestion
        return None


class MonitorApp(App[None]):
    """Tail the proxy logs and prompt for parked hosts; manage mounts."""

    # No command palette: it would only crowd the footer of a 10-line pane.
    ENABLE_COMMAND_PALETTE = False

    # Compact styling: the usual home is a 10-line tmux pane, so the header is
    # one cropped line and the buttons lose their borders (which is what makes
    # a Button one cell tall).
    CSS = """
    #header {
        height: 1;
        background: $panel;
    }
    #policy {
        width: 1fr;
        height: 1;
        padding: 0 1;
    }
    .tab {
        height: 1;
        min-width: 9;
        border: none;
        margin: 0;
    }
    .tab.active {
        background: $accent;
        text-style: bold;
    }
    .tab.flash {
        background: $warning;
        color: $text;
        text-style: bold;
    }
    .action {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0;
        background: $panel-lighten-2;
    }
    #log {
        height: 1fr;
        padding: 0 1;
    }
    #mounts {
        height: 1fr;
    }
    #mount-list {
        height: 1fr;
    }
    MountRow {
        height: 1;
    }
    MountRow .mount-path {
        width: 1fr;
        padding: 0 1;
    }
    MountRow Button {
        height: 1;
        min-width: 4;
        border: none;
        margin: 0 1 0 0;
    }
    MountRow .remove {
        min-width: 3;
        background: $error-darken-2;
    }
    #add-row {
        height: 1;
    }
    #add-mount {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0 1 0 0;
        background: $success-darken-2;
    }
    #add-path {
        height: 1;
        border: none;
        padding: 0 1;
    }
    #domains {
        height: 1fr;
    }
    #domain-list {
        height: 1fr;
    }
    DecisionRow {
        height: 1;
    }
    DecisionRow.hovered {
        background: $panel-lighten-2;
    }
    DecisionRow .domain {
        width: 1fr;
        padding: 0 1;
    }
    /* Wide enough for the longest pair of figures format_bytes can produce
       ("↑1000k ↓1000k"), with the gap on the left: the badge that follows
       brings its own padding. */
    DecisionRow .bytes {
        width: 14;
        padding: 0 0 0 1;
        text-align: right;
        color: $text-muted;
    }
    DecisionRow .badge {
        width: 9;
        padding: 0 1;
        text-style: bold;
    }
    DecisionRow .badge-allow {
        color: $success;
    }
    DecisionRow .badge-deny {
        color: $error;
    }
    DecisionRow Button {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0 1 0 0;
    }
    DecisionRow Button.allow {
        background: $success-darken-2;
    }
    DecisionRow Button.temp {
        background: $success-darken-3;
    }
    DecisionRow Button.deny {
        background: $error-darken-2;
    }
    DecisionRow .remove {
        min-width: 3;
        background: $error-darken-2;
    }
    DecisionRow .scope-tag {
        width: auto;
        padding: 0 1;
        color: $text-muted;
    }
    DecisionRow .scope-global {
        text-style: italic;
    }
    #add-domain-row {
        height: 1;
    }
    #add-domain-btn {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0 1 0 0;
        background: $success-darken-2;
    }
    #add-domain {
        height: 1;
        border: none;
        padding: 0 1;
    }
    #pending {
        height: auto;
        max-height: 60%;
    }
    PendingRow {
        height: 1;
    }
    PendingRow .host {
        width: 1fr;
        padding: 0 1;
        text-style: bold;
    }
    PendingRow Button {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0 1 0 0;
    }
    PendingRow Button.allow {
        background: $success-darken-2;
    }
    PendingRow Button.temp {
        background: $success-darken-3;
    }
    PendingRow Button.deny {
        background: $error-darken-2;
    }
    #ports {
        height: 1fr;
    }
    #port-list {
        height: 1fr;
    }
    #port-pending {
        height: auto;
        max-height: 60%;
    }
    PortForwardRow {
        height: 1;
    }
    PortForwardRow .port-label {
        width: 1fr;
        padding: 0 1;
    }
    PortForwardRow Button {
        height: 1;
        min-width: 3;
        border: none;
        margin: 0 1 0 0;
    }
    PortForwardRow .remove {
        min-width: 3;
        background: $error-darken-2;
    }
    PortPendingRow {
        height: 1;
    }
    PortPendingRow .port {
        width: 1fr;
        padding: 0 1;
        text-style: bold;
    }
    PortPendingRow Button {
        height: 1;
        min-width: 9;
        border: none;
        margin: 0 1 0 0;
    }
    PortPendingRow .forward {
        background: $success-darken-2;
    }
    PortPendingRow .ignore {
        background: $error-darken-3;
    }
    #limits {
        height: 1fr;
    }
    #limit-list {
        height: auto;
    }
    LimitRow {
        height: 1;
    }
    LimitRow .limit-label {
        width: 10;
        padding: 0 1;
        text-style: bold;
    }
    LimitRow .limit-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
    }
    LimitRow .limit-set {
        height: 1;
        min-width: 5;
        border: none;
        margin: 0 1 0 0;
        background: $success-darken-2;
    }
    #workshop {
        height: 1fr;
    }
    #ws-bar {
        height: 1;
    }
    #ws-bar Button {
        height: 1;
        min-width: 5;
        border: none;
        margin: 0 1 0 0;
        background: $panel-lighten-2;
    }
    #ws-rebuild.armed {
        background: $error;
        text-style: bold;
    }
    #ws-state {
        width: 1fr;
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #ws-list {
        height: 1fr;
    }
    WsSdkRow, WsPlugRow {
        height: 1;
    }
    .ws-label {
        width: 1fr;
        padding: 0 1;
    }
    WsSdkRow Button, WsPlugRow Button {
        height: 1;
        min-width: 3;
        border: none;
        margin: 0 1 0 0;
    }
    WsSdkRow .remove, WsPlugRow .ws-disconnect {
        background: $error-darken-2;
    }
    WsPlugRow .ws-connect {
        background: $success-darken-2;
    }
    #ws-add-row {
        height: 1;
    }
    #ws-add-sdk-btn {
        height: 1;
        min-width: 7;
        border: none;
        margin: 0 1 0 0;
        background: $success-darken-2;
    }
    #ws-add-sdk {
        height: 1;
        border: none;
        padding: 0 1;
    }
    #ws-message {
        height: auto;
        max-height: 2;
        padding: 0 1;
        color: $text-muted;
    }
    """

    BINDINGS = [
        Binding("a", f"decide('{netwatch.ALLOW}')", "allow"),
        Binding("t", f"decide('{netwatch.TEMP}')", "allow 15m"),
        Binding("d", f"decide('{netwatch.DENY}')", "deny"),
        Binding("s", f"decide('{netwatch.SKIP}')", "skip"),
        Binding("1", "select_view('network')", "network", show=False),
        Binding("2", "select_view('domains')", "domains", show=False),
        Binding("3", "select_view('mounts')", "mounts", show=False),
        Binding("m", "select_view('mounts')", "mounts", show=False),
        Binding("4", "select_view('ports')", "ports", show=False),
        Binding("p", "select_view('ports')", "ports", show=False),
        Binding("5", "select_view('limits')", "limits", show=False),
        Binding("l", "select_view('limits')", "limits", show=False),
        Binding("6", "select_view('workshop')", "workshop", show=False),
        Binding("w", "select_view('workshop')", "workshop", show=False),
        # Shift-S, not `s`: that one answers Skip to a parked host, and a
        # keystroke that decides a network question must not become a
        # keystroke that moves the terminal somewhere else.
        Binding("S", "shell", "shell", show=False),
        Binding("q", "quit", "quit"),
    ]

    def __init__(
        self,
        work_dir: Path,
        container_name: str | None = None,
        agent: str | None = None,
        profile_name: str | None = None,
        workshop_name: str | None = None,
    ) -> None:
        super().__init__()
        self.work_dir = work_dir
        # The session container whose live mounts a mounts edit should touch
        # (the agent `aiab run` opened this pane for). None when run stand-alone,
        # in which case an edit falls back to every existing container for the
        # directory. The Lxd handle is built lazily, only when a mount op needs
        # it, so the network view never reaches for LXD.
        self.container_name = container_name
        # Which run that container belongs to, for opening a shell in it the
        # way `aiab run` would (see _open_shell). None in a stand-alone
        # monitor, which was never told.
        self.agent = agent
        self.profile_name = profile_name
        self._lxd: Lxd | None = None
        # Serializes mounts edits to workshops, which run in worker threads.
        self._workshop_lock = threading.Lock()
        # The workshops the Workshop tab can show: the one `aiab run
        # --workshop` opened this pane for first, then the others run here.
        # No workshops, no tab.
        self._ws_names = list(
            dict.fromkeys(
                ([workshop_name] if workshop_name else [])
                + workshop.remembered_workshops(work_dir)
            )
        )
        self._ws_index = 0
        # A pane `aiab run --workshop` opened, for a session in a workshop
        # rather than one of aiab's containers.
        self._workshop_mode = workshop_name is not None
        # The shown workshop's definition, once found (see _show_workshop).
        self._ws_path: Path | None = None
        # Whether Rebuild has been pressed once and waits to be confirmed.
        self._rebuild_armed = False
        self.pdir = netwatch.pending_dir(work_dir)
        self.tails = netwatch.log_tails(work_dir)
        # Hosts already decided here whose pending file is still on disk (the
        # proxy removes it within a poll); don't re-prompt for those.
        self._handled: set[str] = set()
        # Number of undecided hosts currently shown; tracked separately from
        # the DOM so check_action can use it even when remove() is still
        # pending (Widget.remove is async).
        self._pending_count: int = 0
        # Which tab fills the middle of the pane.
        self._view = "network"
        # Whether the Network tab is currently lit in its flash cycle (toggled
        # while a decision is pending and another tab has focus).
        self._flash_on = False
        # Port-forwarding state: the cached init PID of the session container
        # (fetched lazily from lxc info, reset when the proc entry vanishes),
        # ports seen on the last poll, when each of those not yet offered for
        # forwarding was first seen (see _PORT_SETTLE), ports the user chose
        # to ignore this session, and ports currently forwarded to the host.
        # Desktop notifications for parked hosts, so a decision is
        # noticeable when nobody is looking at this pane. A no-op when
        # notify-send isn't installed (see aiab.notify).
        self._notifier = notify.Notifier(self._notification_action)
        # What each waiting session has done since it started waiting, keyed
        # by its home key; dropped when the wait ends, so the next one
        # announces itself again.
        self._waits: dict[str, _Wait] = {}
        # Whether the window this pane is in has the user's attention, which
        # decides whether a wait in it is worth a notification at all.
        self._focus = focus.Focus()
        # The proxies' byte counters, as of the last refresh. Cached because
        # the header is redrawn on every poll while the counters only need
        # re-reading (one file per possible session container) about once a
        # second.
        self._usage = netwatch.Usage()
        self._init_pid: int | None = None
        self._known_ports: set[int] = set()
        self._settling_ports: dict[int, float] = {}
        self._ignored_ports: set[int] = set()
        self._forwarded_ports: set[int] = set()

    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Button("Network", id="tab-network", classes="tab")
            yield Button("Domains", id="tab-domains", classes="tab")
            yield Button("Mounts", id="tab-mounts", classes="tab")
            yield Button("Ports", id="tab-ports", classes="tab")
            yield Button("Limits", id="tab-limits", classes="tab")
            yield Button("Workshop", id="tab-workshop", classes="tab")
            yield Static(id="policy")
            # Right of the policy line, away from the tabs: this one acts
            # rather than switching what the pane shows.
            yield Button("Shell", id="shell", classes="action")
        yield RichLog(id="log")
        with Vertical(id="domains"):
            yield VerticalScroll(id="domain-list")
            with Horizontal(id="add-domain-row"):
                yield Button("+ Allow", id="add-domain-btn")
                yield Input(id="add-domain", placeholder="domain to allow")
        with Vertical(id="mounts"):
            yield VerticalScroll(id="mount-list")
            with Horizontal(id="add-row"):
                yield Button("+ Add", id="add-mount")
                yield Input(
                    id="add-path",
                    placeholder="path to mount (read-only)",
                    suggester=PathSuggester(),
                )
        with Vertical(id="ports"):
            yield VerticalScroll(id="port-list")
            yield VerticalScroll(id="port-pending")
        with Vertical(id="limits"):
            yield Vertical(id="limit-list")
        with Vertical(id="workshop"):
            with Horizontal(id="ws-bar"):
                yield Button(self._ws_label(), id="ws-next")
                yield Static(id="ws-state")
                yield Button("Apply", id="ws-apply")
                yield Button("Rebuild", id="ws-rebuild")
                yield Button("Edit", id="ws-edit")
                yield Button("↻", id="ws-reload")
            yield VerticalScroll(id="ws-list")
            with Horizontal(id="ws-add-row"):
                yield Button("+ SDK", id="ws-add-sdk-btn")
                yield Input(id="ws-add-sdk", placeholder="SDK to add: NAME [CHANNEL]")
            yield Static(id="ws-message")
        yield VerticalScroll(id="pending")

    def on_mount(self) -> None:
        self.query_one("#tab-workshop").display = bool(self._ws_names)
        for view in _NOT_FOR_WORKSHOPS:
            self.query_one(f"#tab-{view}").display = not self._workshop_mode
        self._select_view("network")
        self._refresh_policy()
        self.set_interval(netwatch.POLL_INTERVAL, self._poll)
        self.set_interval(_USAGE_REFRESH, self._refresh_usage)
        # A slow blink of the Network tab, so a parked host pulls focus back
        # while you are over on Domains or Mounts.
        self.set_interval(0.6, self._flash_tab)

    # -- network view --

    def _refresh_policy(self) -> None:
        self.query_one("#policy", Static).update(self._policy_line())

    def _policy_line(self) -> str:
        """The header: what directory this is, its mode, and its traffic.

        The byte figure only appears in restricted mode, because that is the
        only mode with a proxy to meter: in open mode the container has its
        own NIC and nothing here can see what goes over it, so a zero would
        read as "nothing happened" when it means "not measured".

        One figure for the session, not a breakdown. The meter sees a
        container and a host, which is not enough to say whose traffic it
        was — an `apt` you ran yourself in a shell in there looks exactly
        like one the agent ran — so any split would be guessing at a line
        the proxy cannot see.
        """
        policy = state.get_network(self.work_dir)
        line = f"{_tilde(self.work_dir)} · mode: {policy['mode']}"
        if policy["mode"] != state.MODE_RESTRICTED:
            return line
        return line + " · net " + _updown(self._usage.totals())

    def _refresh_usage(self) -> None:
        """Re-read the proxies' counters; show them in the header and rows."""
        try:
            self.query_one("#policy", Static)
        except NoMatches:
            return  # a timer tick during teardown; see _poll
        self._usage = netwatch.read_usage(self.work_dir)
        self._refresh_policy()
        for row in self.query(DecisionRow):
            row.set_usage(self._usage.under(row.domain))

    def _poll(self) -> None:
        # Driven by a repeating timer, whose life is not exactly the DOM's: a
        # tick can already be queued when the app starts tearing down, and it
        # then runs against widgets that have been removed. Skip such a tick
        # rather than raise out of the timer — there is nothing left to update,
        # and the app is going away regardless. Everything below is synchronous,
        # so having found these two the rest of the tree is there too.
        try:
            log = self.query_one("#log", RichLog)
            pending = self.query_one("#pending", VerticalScroll)
        except NoMatches:
            return

        for tail in self.tails:
            for line in tail.read_new():
                log.write(line)

        # Mirror the pending dir into the rows: new file, new row; file gone
        # (request resolved or timed out), row gone. A handled host's file
        # vanishing also clears it from _handled, so a later retry of a
        # skipped or timed-out host prompts again.
        present = netwatch.pending_hosts(self.pdir)
        self._handled &= present
        rows = {row.host: row for row in pending.query(PendingRow)}
        removed = [h for h, row in rows.items() if h not in present]
        for host in removed:
            rows[host].remove()
            self._notifier.close(host)
        new = sorted(present - rows.keys() - self._handled)
        for host in new:
            pending.mount(PendingRow(host))
            self._notify_pending(host)
        if new:
            # tmux turns the bell into a visual alert on the window — the
            # "decision pending" signal.
            self.bell()
        self._pending_count += len(new) - len(removed)
        if new or removed:
            self.refresh_bindings()
        self._refresh_policy()
        if not self._workshop_mode:
            self._check_ports()
        self._check_attention()

    def _decide(self, row: PendingRow, action: str) -> None:
        self._notifier.close(row.host)
        self._handled.add(row.host)
        message = netwatch.apply_decision(self.work_dir, row.host, action)
        row.remove()
        self._pending_count -= 1
        self.query_one("#log", RichLog).write(message)
        self._refresh_policy()
        self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Let the a/t/d/s keys decide only on the network tab, when pending."""
        if action == "decide":
            if self._view == "network" and self._pending_count > 0:
                return True
            return None
        if action == "select_view" and self._workshop_mode:
            return parameters[0] not in _NOT_FOR_WORKSHOPS
        return True

    def action_shell(self) -> None:
        """Open, or switch to, a shell in the session container."""
        self._open_shell()

    def _open_shell(self) -> None:
        """Show a shell window for this pane's container (see aiab.shellwin).

        Reports into the log rather than raising: the pane is a control panel
        that has to survive whatever tmux says, and a monitor that was never
        told which container it is steering (a stand-alone one) has no shell
        to offer.
        """
        if self.container_name is None or self.agent is None:
            self._write_log("no session container here to open a shell in")
            return
        try:
            outcome = shellwin.show(
                self.work_dir,
                self.container_name,
                self.agent,
                profile=self.profile_name,
            )
        except shellwin.Error as e:
            self._write_log(f"shell: {e}")
            return
        # Said out loud because the switch may not be visible: in a session
        # group the window joins every terminal's list, but only the session
        # this pane belongs to follows it there.
        self._write_log(outcome.describe())

    def action_decide(self, action: str) -> None:
        """Apply a keystroke decision to the oldest pending host."""
        rows = self.query(PendingRow)
        if rows:
            self._decide(rows.first(), action)

    def _notify_pending(self, host: str) -> None:
        """Ask about a newly parked host on the desktop as well as in here.

        The buttons are the pane's, minus Skip: ignoring the notification
        already is Skip, and a fourth button would only crowd the banner.
        """
        self._notifier.notify(
            host,
            f"aiab: allow {host}?",
            f"An agent working in {self.work_dir.name} wants to reach it.",
            [
                (netwatch.ALLOW, "Allow"),
                (netwatch.TEMP, "15m"),
                (netwatch.DENY, "Deny"),
            ],
        )

    def _check_attention(self) -> None:
        """Notify about an agent that has been waiting on the user too long.

        The agent records *since when* it has been waiting (aiab.attention);
        the delay before that is worth interrupting for is decided here. A
        wait that ends — you answered, or the session finished — takes its
        notification down with it.

        So does looking: aiab.focus says when the agent's window has your
        attention, and a banner about something you are looking at is noise.
        What looking is worth afterwards depends on what the agent is waiting
        for (attention.is_ask). A turn that has merely ended has nothing more
        to say, so seeing it is the end of the matter and it is never raised
        again. A question is not answered by being looked at, so leaving it
        unanswered re-arms the countdown — a glance is not an answer and the
        agent is still sitting there — unless you pressed a key while you were
        there, which is you dealing with it in your own time and not something
        to interrupt you about twice. Where focus cannot be established at all
        (no tmux, a terminal that doesn't report it) every wait behaves as it
        did before any of this: announced once, DELAY after it started.

        Nothing is asked of tmux while no agent is waiting, which is nearly
        all the time.
        """
        waiting = attention.waiting(self.work_dir)
        for key in sorted(self._waits.keys() - waiting.keys()):
            if self._waits.pop(key).shown:
                self._notifier.close(_ATTENTION_PREFIX + key)
        if not waiting:
            return
        look = self._focus.look()
        now = time.time()
        for key, (since, reason) in sorted(waiting.items()):
            wait = self._waits.get(key)
            if wait is None or wait.since != since:
                # One we haven't weighed up before: either the first wait of
                # this session or a rewritten file, which means the agent is
                # waiting on something else now and the question is new.
                wait = self._waits[key] = _Wait(since=since, armed=since)
            if look.focused:
                wait.seen = True
                if look.typed or not attention.is_ask(reason):
                    # A key pressed while you were there is you dealing with
                    # it; and a wait that is only "your turn" is dealt with by
                    # being seen.
                    wait.done = True
                if wait.shown:
                    self._notifier.close(_ATTENTION_PREFIX + key)
                    wait.shown = False
                continue
            if wait.seen:
                # You looked, and you are somewhere else again with the agent
                # still waiting: start the clock over.
                wait.seen = False
                wait.armed = now
            if wait.shown or wait.done or now - wait.armed < attention.DELAY:
                continue
            wait.shown = True
            self._notifier.notify(
                _ATTENTION_PREFIX + key,
                attention.summary(key),
                attention.body(reason, self.work_dir),
            )
            self._write_log(f"{key}: {reason.lower()}")

    def _notification_action(self, host: str, action: str) -> None:
        """A decision clicked on a desktop notification (notifier thread).

        Hop onto the UI thread to apply it, and drop it if the app has already
        gone — a verdict has nowhere to land once the monitor has exited.
        """
        with contextlib.suppress(RuntimeError):
            self.call_from_thread(self._decide_host, host, action)

    def _decide_host(self, host: str, action: str) -> None:
        """Apply a decision that came from outside the pane, by host.

        The row may be gone already: the proxy waits 60s for a verdict and the
        notification outlives that. Recording the rule anyway is still the
        useful thing to do — it's exactly what the Domains tab would have
        written, and it's what makes the agent's next attempt go straight
        through.
        """
        for row in self.query(PendingRow):
            if row.host == host:
                self._decide(row, action)
                return
        self._handled.add(host)
        self._write_log(netwatch.apply_decision(self.work_dir, host, action))
        self._refresh_policy()

    # -- tab switching --

    def action_select_view(self, view: str) -> None:
        self._select_view(view)

    def _select_view(self, view: str) -> None:
        self._view = view
        self.query_one("#log").display = view == "network"
        self.query_one("#pending").display = view == "network"
        self.query_one("#domains").display = view == "domains"
        self.query_one("#mounts").display = view == "mounts"
        self.query_one("#ports").display = view == "ports"
        self.query_one("#limits").display = view == "limits"
        self.query_one("#workshop").display = view == "workshop"
        for name in _VIEWS:
            self.query_one(f"#tab-{name}", Button).set_class(name == view, "active")
        if view == "domains":
            self._refresh_domains()
        elif view == "mounts":
            self._refresh_mounts()
        elif view == "ports":
            self._refresh_ports()
        elif view == "limits":
            self._refresh_limits()
        elif view == "workshop":
            self._refresh_workshop()
        self._flash_tab()  # stop flashing the moment the Network tab is opened
        self.refresh_bindings()

    def _flash_tab(self) -> None:
        """Blink the Network tab while a host is parked and another tab shows."""
        try:
            tab = self.query_one("#tab-network", Button)
        except NoMatches:
            return  # a timer tick during teardown; see _poll
        if self._pending_count > 0 and self._view != "network":
            self._flash_on = not self._flash_on
        else:
            self._flash_on = False
        tab.set_class(self._flash_on, "flash")

    # -- domains view --

    @staticmethod
    def _decision_rows(
        policy: state.NetworkPolicy, *, editable: bool
    ) -> list[DecisionRow]:
        """DecisionRows for one policy's all-agents and per-agent rules.

        Allowed domains first, then denied; alphabetical within each group so
        rows are easy to find and stay put when a flip moves a domain between
        the groups (the policy lists themselves are in decision order).
        """
        rows = [
            DecisionRow(a["domain"], netwatch.ALLOW, a["expires"], editable=editable)
            for a in sorted(policy["allow"], key=lambda a: a["domain"])
        ] + [
            DecisionRow(d, netwatch.DENY, editable=editable)
            for d in sorted(policy["deny"])
        ]
        for agent_name, bucket in sorted(policy.get("agents", {}).items()):
            rows += [
                DecisionRow(
                    a["domain"],
                    netwatch.ALLOW,
                    a["expires"],
                    agent=agent_name,
                    editable=editable,
                )
                for a in sorted(bucket["allow"], key=lambda a: a["domain"])
            ] + [
                DecisionRow(d, netwatch.DENY, agent=agent_name, editable=editable)
                for d in sorted(bucket["deny"])
            ]
        return rows

    def _refresh_domains(self) -> None:
        domain_list = self.query_one("#domain-list", VerticalScroll)
        # This directory's rules (editable here) first, then the global ones
        # (aiab.net --global) — shown read-only, since editing them from a
        # single directory's view would be surprising.
        rows = self._decision_rows(
            state.get_network(self.work_dir), editable=True
        ) + self._decision_rows(state.get_global_network(), editable=False)
        # Fill in the figures from the cache before the rows go up, so opening
        # the tab doesn't show an empty column until the next refresh tick.
        for row in rows:
            row.set_usage(self._usage.under(row.domain))
        self._replace_rows(domain_list, DecisionRow, rows)

    def _decide_domain(self, row: DecisionRow, action: str) -> None:
        self._write_log(
            netwatch.apply_decision(self.work_dir, row.domain, action, agent=row.agent)
        )
        self._refresh_domains()
        self._refresh_policy()

    def _add_domain(self, raw: str) -> None:
        domain = raw.strip()
        if not domain:
            return
        self._write_log(netwatch.apply_decision(self.work_dir, domain, netwatch.ALLOW))
        self._refresh_domains()
        self._refresh_policy()

    def _remove_domain(self, row: DecisionRow) -> None:
        # Allow and deny are disjoint, so the domain is in at most one list;
        # drop it from both so the host is parked and re-prompted next time.
        state.remove_network_allow(self.work_dir, row.domain, agent=row.agent)
        state.remove_network_deny(self.work_dir, row.domain, agent=row.agent)
        tag = f" [{row.agent}]" if row.agent else ""
        self._write_log(f"removed {row.domain}{tag}")
        self._refresh_domains()
        self._refresh_policy()

    # -- mounts view --

    def _refresh_mounts(self) -> None:
        mount_list = self.query_one("#mount-list", VerticalScroll)
        rows = [
            MountRow(m["source"], m["readonly"])
            for m in state.get_mounts(self.work_dir)
        ]
        self._replace_rows(mount_list, MountRow, rows)

    def _containers(self) -> list[Container]:
        """The session containers a mounts edit should apply to, live.

        The named one when `aiab run` handed us a container, otherwise every
        agent container that currently exists for the directory (so a stand-
        alone monitor still reaches running sessions). An empty list — no LXD,
        nothing running — just means the edit is recorded for the next run.
        """
        if self._lxd is None:
            self._lxd = Lxd(PROJECT)
        try:
            if self.container_name is not None:
                container = self._lxd.container(self.container_name)
                return [container] if container.exists() else []
            return [
                container
                for agent in agents.AGENT_NAMES
                for prefix in profiles.session_prefixes(agent)
                for container in [self._lxd.container_for_dir(self.work_dir, prefix)]
                if container.exists()
            ]
        except OSError:  # lxc not installed / not reachable
            return []

    def _write_log(self, message: str) -> None:
        self.query_one("#log", RichLog).write(message)

    def _replace_rows(
        self, container: Widget, row_type: type[Widget], rows: Sequence[Widget]
    ) -> None:
        """Replace the row widgets in a list-like container."""
        for row in container.query(row_type):
            row.remove()
        for row in rows:
            container.mount(row)

    def _apply_to_containers(self, describe: str, op) -> None:
        """Run a device op on each target container, logging its output.

        The Container methods narrate to stderr; capture that so it lands in
        the log pane instead of corrupting the live display, and report a
        failure there too rather than tearing the app down.
        """
        captured = io.StringIO()
        try:
            with contextlib.redirect_stderr(captured):
                for container in self._containers():
                    op(container)
        except Exception as exc:  # an lxc call failed; keep the UI alive
            self._write_log(f"{describe} failed: {exc}")
        for line in captured.getvalue().splitlines():
            self._write_log(line)

    def _apply_to_workshops(
        self, describe: str, op: Callable[[workshop.Workshop], None]
    ) -> None:
        """Run a mounts edit on the directory's workshops, if it has any.

        These are the workshops `aiab run --workshop` has used here (see
        aiab.workshop), and an edit there changes the workshop's definition
        and may refresh it, which takes a while: it runs in a worker thread,
        one edit at a time, reporting to the log pane.
        """
        names = workshop.remembered_workshops(self.work_dir)
        if not names:
            return

        def log(message: str) -> None:
            self.call_from_thread(self._write_log, message)

        def run() -> None:
            with self._workshop_lock:
                for name in names:
                    ws = workshop.Workshop(
                        name=name, cwd=self.work_dir, quiet=True, say=log
                    )
                    try:
                        op(ws)
                    except Exception as exc:  # keep the UI alive
                        log(f"{describe} in workshop {name} failed: {exc}")

        self.run_worker(run, thread=True, group="workshop-mounts")

    def _add_mount(self, raw_path: str, readonly: bool) -> None:
        path = Path(raw_path).expanduser()
        try:
            source = str(path.resolve(strict=True))
        except OSError:
            self._write_log(f"no such directory: {raw_path}")
            return
        if not Path(source).is_dir():
            self._write_log(f"not a directory: {source}")
            return
        state.set_mount(self.work_dir, source, readonly)
        self._apply_to_containers(
            f"mount {source}",
            lambda c: c.add_device(source, work_prefix=WORK_PREFIX, readonly=readonly),
        )
        self._apply_to_workshops(
            f"mount {source}",
            lambda ws: workshop.add_mounts(ws, [Path(source)], readonly),
        )
        self._refresh_mounts()

    def _toggle_mode(self, row: MountRow) -> None:
        readonly = not row.readonly
        state.set_mount(self.work_dir, row.source, readonly)
        self._apply_to_containers(
            f"remount {row.source}",
            lambda c: c.add_device(
                row.source, work_prefix=WORK_PREFIX, readonly=readonly
            ),
        )
        self._apply_to_workshops(
            f"remount {row.source}",
            lambda ws: workshop.add_mounts(ws, [Path(row.source)], readonly),
        )
        self._refresh_mounts()

    def _remove_mount(self, row: MountRow) -> None:
        state.remove_mount(self.work_dir, row.source)
        self._apply_to_containers(
            f"unmount {row.source}",
            lambda c: c.remove_dir_device(row.source),
        )
        self._apply_to_workshops(
            f"unmount {row.source}",
            lambda ws: workshop.remove_mounts(ws, [Path(row.source)]),
        )
        self._refresh_mounts()

    # -- ports view --

    def _get_init_pid(self) -> int | None:
        """Return the session container's init PID, fetched lazily and cached.

        Resets the cache when the proc entry for the stored PID disappears
        (container restarted), so a new lookup picks up the new PID.
        """
        if self._init_pid is not None:
            if Path(f"/proc/{self._init_pid}/net/tcp").exists():
                return self._init_pid
            # Container restarted; clear stale state so the new process is
            # detected fresh and pending rows for old ports are cleaned up.
            self._init_pid = None
            self._known_ports.clear()
            self._settling_ports.clear()
        containers = self._containers()
        if not containers:
            return None
        try:
            pid = containers[0].init_pid()
            if pid:
                self._init_pid = pid
            return pid
        except Exception:
            return None

    def _check_ports(self) -> None:
        """Detect newly opened listening ports and prompt to forward them."""
        init_pid = self._get_init_pid()
        if init_pid is None:
            return
        current = _read_listening_ports(init_pid)
        now = time.monotonic()
        for port in current - self._known_ports:
            self._settling_ports[port] = now
        gone_ports = self._known_ports - current
        self._known_ports = current
        settled = sorted(
            port
            for port, since in self._settling_ports.items()
            if now - since >= _PORT_SETTLE
        )
        for port in settled:
            del self._settling_ports[port]
        new_ports = [
            port
            for port in settled
            if port not in self._ignored_ports and port not in self._forwarded_ports
        ]

        pending = self.query_one("#port-pending", VerticalScroll)
        rows = {row.port: row for row in pending.query(PortPendingRow)}

        for port in gone_ports:
            if self._settling_ports.pop(port, None) is not None:
                # Gone before it was ever offered: nothing to say about it.
                continue
            if port in rows:
                rows[port].remove()
                self._write_log(f"port :{port} closed before a decision was made")
            elif port in self._forwarded_ports:
                self._write_log(f"port :{port} closed (forward still active)")

        for port in new_ports:
            pending.mount(PortPendingRow(port))
            self._write_log(f"port :{port} opened — forward to host? (Ports tab)")

        if new_ports:
            self.bell()

    def _refresh_ports(self) -> None:
        port_list = self.query_one("#port-list", VerticalScroll)
        rows = [PortForwardRow(port) for port in sorted(self._forwarded_ports)]
        self._replace_rows(port_list, PortForwardRow, rows)

    def _forward_port(self, row: PortPendingRow) -> None:
        port = row.port
        self._forwarded_ports.add(port)
        self._apply_to_containers(
            f"forward port {port}",
            lambda c, p=port: c.add_proxy_device(
                f"fwd-{p}",
                listen=f"tcp:127.0.0.1:{p}",
                connect=f"tcp:127.0.0.1:{p}",
                bind="host",
            ),
        )
        row.remove()
        self.query_one("#port-list", VerticalScroll).mount(PortForwardRow(port))
        self._write_log(f"forwarding localhost:{port} → container:{port}")

    def _remove_forward(self, row: PortForwardRow) -> None:
        port = row.port
        self._forwarded_ports.discard(port)
        self._apply_to_containers(
            f"remove forward for port {port}",
            lambda c, p=port: c.remove_device(f"fwd-{p}"),
        )
        row.remove()
        self._write_log(f"removed forwarding for port {port}")

    def _ignore_port(self, row: PortPendingRow) -> None:
        self._ignored_ports.add(row.port)
        row.remove()

    # -- limits view --

    def _refresh_limits(self) -> None:
        limit_list = self.query_one("#limit-list", Vertical)
        limits = state.get_limits(self.work_dir)
        rows = [
            LimitRow("cpu", str(limits["cpu"])),
            LimitRow("memory", limits["memory"]),
        ]
        self._replace_rows(limit_list, LimitRow, rows)

    def _apply_limit(self, field: str, value: str) -> None:
        limits = state.get_limits(self.work_dir)
        try:
            if field == "cpu":
                limits["cpu"] = state.parse_cpu(value)
            elif field == "memory":
                limits["memory"] = state.parse_memory(value)
            else:
                return
        except ValueError as e:
            self._write_log(str(e))
            return
        state.set_limits(self.work_dir, limits)
        self._apply_to_containers(
            f"set {field}={value}",
            lambda c, lim=limits: c.apply_limits(lim["cpu"], lim["memory"]),
        )
        self._write_log(f"set {field}={value}")
        self._refresh_limits()

    # -- workshop view --

    def _ws_label(self) -> str:
        if not self._ws_names:
            return ""
        name = self._ws_names[self._ws_index]
        return f"◂ {name} ▸" if len(self._ws_names) > 1 else name

    def _ws(self) -> workshop.Workshop:
        """The shown workshop, narrating from a worker thread."""
        return workshop.Workshop(
            name=self._ws_names[self._ws_index],
            cwd=self.work_dir,
            quiet=True,
            say=lambda m: self.call_from_thread(self._ws_message, m),
        )

    def _ws_message(self, message: str) -> None:
        """Say something on the Workshop tab, and in the log."""
        self._write_log(message)
        with contextlib.suppress(NoMatches):
            self.query_one("#ws-message", Static).update(message)

    def _refresh_workshop(self) -> None:
        """Re-read the shown workshop, in a worker thread (it's a few
        Workshop CLI calls); _show_workshop puts it up."""
        if not self._ws_names:
            return
        ws = self._ws()

        def load() -> None:
            status: str | None = None
            info: workshop.Info | None = None
            connections: list[workshop.Connection] = []
            path: Path | None = None
            defined: list[tuple[str, str]] = []
            problems: list[str] = []
            with self._workshop_lock:
                try:
                    status = ws.status()
                    if status not in (None, "Off"):
                        info = ws.info()
                        connections = ws.connections()
                except workshop.WorkshopError as e:
                    problems.append(str(e))
                try:
                    path = workshop.definition_path(ws, info)
                    defined = workshop.defined_sdks(path)
                except workshop.WorkshopError as e:
                    problems.append(str(e))
            self.call_from_thread(
                self._show_workshop,
                ws.name,
                status,
                workshop.sdk_entries(defined, info),
                connections,
                path,
                problems,
            )

        self.run_worker(load, thread=True, group="workshop")

    def _show_workshop(
        self,
        name: str,
        status: str | None,
        sdks: list[workshop.SdkEntry],
        connections: list[workshop.Connection],
        path: Path | None,
        problems: list[str],
    ) -> None:
        if name != self._ws_names[self._ws_index]:
            return  # cycled on to another workshop meanwhile
        self._ws_path = path
        state_line = status or "not found"
        if path is not None:
            state_line += f" · {_tilde(path)}"
        try:
            self.query_one("#ws-state", Static).update(state_line)
            ws_list = self.query_one("#ws-list", VerticalScroll)
        except NoMatches:
            return  # tearing down
        rows: list[Widget] = [WsSdkRow(e) for e in sdks]
        rows += [WsPlugRow(c, name) for c in connections if c.plug]
        for old in ws_list.query("WsSdkRow, WsPlugRow"):
            old.remove()
        for row in rows:
            ws_list.mount(row)
        for problem in problems:
            self._ws_message(problem)

    def _ws_do(self, describe: str, op: Callable[[workshop.Workshop], None]) -> None:
        """Run a change to the shown workshop in a worker thread, then
        re-read it."""
        ws = self._ws()

        def run() -> None:
            with self._workshop_lock:
                try:
                    op(ws)
                except Exception as exc:  # keep the UI alive
                    message = f"{describe} failed: {exc}"
                    if workshop.CANNOT_REFRESH_IN_PLACE in str(exc):
                        message += "\nRebuild applies it."
                    ws.say(message)
            self.call_from_thread(self._refresh_workshop)

        self.run_worker(run, thread=True, group="workshop")

    def _ws_definition_op(
        self, describe: str, op: Callable[[workshop.Workshop, Path], None]
    ) -> None:
        path = self._ws_path
        if path is None:
            self._ws_message(f"{describe}: couldn't find the workshop's definition")
            return
        self._ws_do(describe, lambda ws: op(ws, path))

    def _ws_cycle(self) -> None:
        self._ws_index = (self._ws_index + 1) % len(self._ws_names)
        self._ws_path = None
        self._disarm_rebuild()
        self.query_one("#ws-next", Button).label = self._ws_label()
        self.query_one("#ws-state", Static).update("")
        self._refresh_workshop()

    def _ws_add_sdk(self, raw: str) -> None:
        words = raw.split()
        if not words:
            return
        if len(words) > 2:
            self._ws_message("an SDK to add is NAME, or NAME CHANNEL")
            return
        name, channel = words[0], words[1] if len(words) > 1 else ""
        self._ws_definition_op(
            f"add SDK {name}",
            lambda ws, path: workshop.add_sdk(ws, path, name, channel),
        )

    def _ws_rebuild(self) -> None:
        """Rebuild on the second press: it can't be undone."""
        if not self._rebuild_armed:
            self._rebuild_armed = True
            button = self.query_one("#ws-rebuild", Button)
            button.label = "Sure?"
            button.add_class("armed")
            self._ws_message(
                "Rebuilding applies all of the definition, but discards changes "
                "made inside the workshop since it was launched or refreshed, "
                "and stops what runs in it, the agent included. Press Sure? "
                "to go ahead."
            )
            self.set_timer(_REBUILD_CONFIRM, self._disarm_rebuild)
            return
        self._disarm_rebuild()
        self._ws_do("rebuild", workshop.rebuild)

    def _disarm_rebuild(self) -> None:
        self._rebuild_armed = False
        with contextlib.suppress(NoMatches):
            button = self.query_one("#ws-rebuild", Button)
            button.label = "Rebuild"
            button.remove_class("armed")

    def _ws_edit(self) -> None:
        """Open the definition in $EDITOR, in a tmux window of its own."""
        path = self._ws_path
        if path is None:
            self._ws_message("couldn't find the workshop's definition")
            return
        if "TMUX" not in os.environ:
            self._ws_message(f"the definition is {path}")
            return
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "editor"
        r = subprocess.run(
            [
                "tmux",
                "new-window",
                "-n",
                path.name,
                f"{editor} {shlex.quote(str(path))}",
            ],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            self._ws_message(f"couldn't open an editor: {r.stderr.strip()}")
        else:
            self._ws_message(
                f"Editing {_tilde(path)}; Apply (or Rebuild) when you're done."
            )

    def _handle_ws_button(self, button_id: str) -> bool:
        if button_id == "ws-next":
            self._ws_cycle()
        elif button_id == "ws-apply":
            self._ws_do("apply", workshop.apply_in_place)
        elif button_id == "ws-rebuild":
            self._ws_rebuild()
        elif button_id == "ws-edit":
            self._ws_edit()
        elif button_id == "ws-reload":
            self._refresh_workshop()
        else:
            return False
        return True

    def _handle_ws_row(self, row: Widget, button: Button) -> None:
        if isinstance(row, WsSdkRow):
            name = row.entry.name
            self._ws_definition_op(
                f"remove SDK {name}",
                lambda ws, path: workshop.remove_sdk(ws, path, name),
            )
        elif isinstance(row, WsPlugRow):
            c = row.connection
            if button.name == "disconnect":
                self._ws_do(
                    f"disconnect {c.plug}", lambda ws: ws.disconnect(c.plug, c.slot)
                )
            else:
                self._ws_do(
                    f"connect {c.plug}", lambda ws: ws.connect(c.plug, c.interface)
                )

    def on_unmount(self) -> None:
        """Drop what outlives the pane: notifications, then port forwards."""
        self._notifier.close_all()
        for port in list(self._forwarded_ports):
            self._apply_to_containers(
                f"remove forward for port {port}",
                lambda c, p=port: c.remove_device(f"fwd-{p}"),
            )

    # -- shared event handling --

    def _focus_add_input(self, button_id: str) -> bool:
        if button_id == "add-mount":
            self.query_one("#add-path", Input).focus()
            return True
        if button_id == "add-domain-btn":
            self.query_one("#add-domain", Input).focus()
            return True
        if button_id == "ws-add-sdk-btn":
            self.query_one("#ws-add-sdk", Input).focus()
            return True
        return False

    def _handle_row_button(self, button: Button) -> None:
        row = button.parent
        if isinstance(row, PendingRow):
            self._decide(row, button.name or netwatch.SKIP)
        elif isinstance(row, DecisionRow):
            if button.name == "remove":
                self._remove_domain(row)
            else:
                self._decide_domain(row, button.name or netwatch.ALLOW)
        elif isinstance(row, MountRow):
            if button.name == "remove":
                self._remove_mount(row)
            else:
                self._toggle_mode(row)
        elif isinstance(row, PortPendingRow):
            if button.name == "forward":
                self._forward_port(row)
            else:
                self._ignore_port(row)
        elif isinstance(row, PortForwardRow):
            self._remove_forward(row)
        elif isinstance(row, LimitRow):
            self._apply_limit(row.field, row.query_one(Input).value.strip())
        elif isinstance(row, (WsSdkRow, WsPlugRow)):
            self._handle_ws_row(row, button)

    def _handle_input(self, event: Input.Submitted) -> None:
        input_id = event.input.id
        if input_id == "add-path":
            value = event.value.strip()
            if value:
                self._add_mount(value, readonly=True)  # default new mounts to ro
            event.input.value = ""
        elif input_id == "add-domain":
            self._add_domain(event.value)
            event.input.value = ""
        elif input_id == "ws-add-sdk":
            self._ws_add_sdk(event.value)
            event.input.value = ""
        elif input_id and input_id.startswith("limit-"):
            row = event.input.parent
            if isinstance(row, LimitRow):
                self._apply_limit(row.field, event.value.strip())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if button.id and button.id.startswith("tab-"):
            self._select_view(button.id.removeprefix("tab-"))
            return
        if button.id == "shell":
            self._open_shell()
            return
        if button.id and self._focus_add_input(button.id):
            return
        if button.id and self._handle_ws_button(button.id):
            return
        self._handle_row_button(button)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._handle_input(event)


def monitor(
    work_dir: Path,
    container_name: str | None = None,
    agent: str | None = None,
    profile_name: str | None = None,
    workshop_name: str | None = None,
) -> int:
    """Run the textual monitor UI for a directory; return an exit code."""
    if not sys.stdin.isatty():
        print("aiab monitor needs an interactive terminal", file=sys.stderr)
        return 1
    with netwatch.attached(netwatch.pending_dir(work_dir)):
        MonitorApp(work_dir, container_name, agent, profile_name, workshop_name).run()
    return 0
