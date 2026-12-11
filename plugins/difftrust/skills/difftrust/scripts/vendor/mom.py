#!/usr/bin/env python3
# mom: one command line entry point, one product per subcommand.
#
#   mom flow pr      open a pull request for the commits that are not on the mainline yet,
#                    attach the agent sessions they were written in (Claude Code, Codex, OpenCode,
#                    Cursor, GitHub Copilot), and review it in Flow
#
# A single file on the standard library (Python 3.8+), so that installing it is one curl.
from __future__ import annotations

__version__ = "0.3.0"

import argparse
import contextlib
import getpass
import gzip
import hashlib
import http.client
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # POSIX only. Without them the pickers fall back to typed answers.
    import select
    import termios
    import tty
except ImportError:  # pragma: no cover
    termios = None  # type: ignore[assignment]

# ══════════════════════════════════════════════════════════════════ terminal ══

RGB = {
    "mint": (143, 209, 177),
    "sky": (150, 199, 223),
    "blue": (132, 166, 255),
    "violet": (197, 169, 227),
    "pink": (240, 149, 180),
    "amber": (226, 180, 110),
    "red": (240, 149, 140),
    "green": (134, 207, 162),
    "dim": (143, 145, 150),
    "faint": (95, 98, 104),
    "white": (236, 235, 231),
}
# The same names for terminals without 24-bit colour: xterm-256 index, then the 16-colour code.
FALLBACK = {
    "mint": (115, 36), "sky": (110, 36), "blue": (111, 34), "violet": (183, 35), "pink": (211, 35),
    "amber": (179, 33), "red": (210, 31), "green": (114, 32), "dim": (245, 90), "faint": (240, 90),
    "white": (255, 97),
}
GRADIENT = ["mint", "sky", "blue", "violet", "pink"]
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class Term:
    """What the terminal can show: colour depth, Unicode, width, and whether a person is at it."""

    def __init__(self) -> None:
        env = os.environ
        self.out_tty = sys.stdout.isatty()
        self.interactive = self.out_tty and sys.stdin.isatty() and termios is not None
        truecolor = env.get("COLORTERM", "").lower() in ("truecolor", "24bit")
        if env.get("NO_COLOR") or env.get("TERM") == "dumb":
            self.depth = 0
        elif env.get("FORCE_COLOR") or env.get("CLICOLOR_FORCE"):
            self.depth = 3 if truecolor or env.get("FORCE_COLOR") == "3" else 2
        elif not self.out_tty:
            self.depth = 0
        else:
            self.depth = 3 if truecolor else 2 if "256" in env.get("TERM", "") else 1
        self.unicode = "utf" in (getattr(sys.stdout, "encoding", "") or "").lower()

    @property
    def width(self) -> int:
        return max(40, min(shutil.get_terminal_size((88, 24)).columns, 110))

    @property
    def rows(self) -> int:
        return shutil.get_terminal_size((88, 24)).lines

    def rgb(self, color: tuple, text: str, bold: bool = False) -> str:
        if not self.depth or not text:
            return text
        r, g, b = color
        if self.depth == 3:
            code = "38;2;%d;%d;%d" % (r, g, b)
        elif self.depth == 2:
            code = "38;5;%d" % (16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5))
        else:
            code = "36"
        return "\x1b[%s%sm%s\x1b[0m" % ("1;" if bold else "", code, text)

    def paint(self, text: str, color: str | None = None, bold: bool = False, underline: bool = False) -> str:
        if not self.depth or not text:
            return text
        codes = []
        if bold:
            codes.append("1")
        if underline:
            codes.append("4")
        if color:
            if self.depth == 3:
                codes.append("38;2;%d;%d;%d" % RGB[color])
            elif self.depth == 2:
                codes.append("38;5;%d" % FALLBACK[color][0])
            else:
                codes.append(str(FALLBACK[color][1]))
        return "\x1b[%sm%s\x1b[0m" % (";".join(codes), text) if codes else text

    def gradient(self, text: str, bold: bool = False, shade: float = 1.0, span: int | None = None, start: int = 0) -> str:
        """Colours each character along the brand gradient. `span` is the width the gradient runs over."""
        if not self.depth:
            return text
        if self.depth == 1:
            return self.paint(text, "sky", bold=bold)
        total = max((span or len(text)) - 1, 1)
        out = []
        for i, ch in enumerate(text):
            if ch == " ":
                out.append(ch)
                continue
            out.append(self.rgb(tuple(int(c * shade) for c in gradient_at((start + i) / total)), ch, bold))
        return "".join(out)


def gradient_at(t: float) -> tuple:
    t = min(max(t, 0.0), 1.0) * (len(GRADIENT) - 1)
    i = min(int(t), len(GRADIENT) - 2)
    a, b = RGB[GRADIENT[i]], RGB[GRADIENT[i + 1]]
    return tuple(int(a[k] + (b[k] - a[k]) * (t - i)) for k in range(3))


T = Term()


def c(text, color=None, bold=False, underline=False) -> str:
    return T.paint(str(text), color, bold, underline)


def glyph(fancy: str, plain: str) -> str:
    return fancy if T.unicode else plain


def width_of(text: str) -> int:
    """Columns a string takes on screen: colour codes take none, wide characters take two."""
    n = 0
    for ch in ANSI_RE.sub("", text):
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def clip(text: str, limit: int) -> str:
    """Cuts plain text to `limit` columns, ending in an ellipsis when it had to cut."""
    text = " ".join(text.split())
    if width_of(text) <= limit:
        return text
    out, n = [], 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 0 if unicodedata.combining(ch) else 1
        if n + w > limit - 1:
            break
        out.append(ch)
        n += w
    return "".join(out).rstrip() + glyph("…", "~")


def tilde(path) -> str:
    """A path the way people write it: ~ for the home directory."""
    path, home = str(path), str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def pad(text: str, size: int) -> str:
    return text + " " * max(0, size - width_of(text))


def say(line: str = "") -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def ok(text: str) -> None:
    say("  %s %s" % (c(glyph("✔", "ok"), "green", bold=True), text))


def warn(text: str) -> None:
    say("  %s %s" % (c(glyph("▲", "!"), "amber", bold=True), text))


def note(text: str) -> None:
    say("  %s %s" % (c(glyph("●", "*"), "sky"), text))


def detail(text: str) -> None:
    say("    " + c(text, "dim"))


class Fail(Exception):
    """Something the person can act on. `hint` says what to do next."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


# ── graphics ─────────────────────────────────────────────────────────────────

FLOW_ART = [
    "███████╗██╗      ██████╗ ██╗    ██╗",
    "██╔════╝██║     ██╔═══██╗██║    ██║",
    "█████╗  ██║     ██║   ██║██║ █╗ ██║",
    "██╔══╝  ██║     ██║   ██║██║███╗██║",
    "██║     ███████╗╚██████╔╝╚███╔███╔╝",
    "╚═╝     ╚══════╝ ╚═════╝  ╚══╝╚══╝ ",
]
FLOW_ART_PLAIN = [
    " _____ _     _____        __",
    "|  ___| |   / _ \\ \\      / /",
    "| |_  | |  | | | \\ \\ /\\ / / ",
    "|  _| | |__| |_| |\\ V  V /  ",
    "|_|   |_____\\___/  \\_/\\_/   ",
]
MOM_ART = ["┏┳┓┏━┓┏┳┓", "┃┃┃┃ ┃┃┃┃", "╹ ╹┗━┛╹ ╹"]
TAGLINE = "Understand the change. Follow the logic. Review with confidence."


def wave(cols: int, phase: float = 0.0) -> str:
    """A sine wave drawn with block elements: the water under the wordmark."""
    if not T.unicode:
        return "~" * cols
    blocks = "▁▂▃▄▅▆▇"
    return "".join(blocks[int(round((math.sin(i * 0.52 + phase) + 1) / 2 * (len(blocks) - 1)))] for i in range(cols))


def flow_banner(compact: bool = False) -> None:
    """The Flow wordmark over a wave, in the brand gradient."""
    say()
    if compact or T.width < 46:
        say("  %s  %s" % (T.gradient(wave(9), bold=True), T.gradient("F L O W", bold=True)))
        say()
        return
    art = FLOW_ART if T.unicode else FLOW_ART_PLAIN
    cols = max(len(row) for row in art)
    for row in art:
        line = []
        for i, ch in enumerate(row):
            # The box-drawing strokes are the letters' shadow: same hue, darker.
            shade = 0.5 if ch in "╗╔╝╚═║" else 1.0
            line.append(T.gradient(ch, bold=shade == 1.0, shade=shade, span=cols, start=i))
        say("  " + "".join(line))
    say("  " + T.gradient(wave(cols), shade=0.8))
    say("  " + c(TAGLINE if T.width >= len(TAGLINE) + 4 else "Guided review for agent-written PRs", "dim"))
    say()


def mom_banner() -> None:
    say()
    if T.unicode:
        for row in MOM_ART:
            say("  " + T.gradient(row, bold=True))
    else:
        say("  " + c("mom", "sky", bold=True))
    say("  " + c("v%s" % __version__, "dim"))
    say()


STAGES = ["Changes", "Sessions", "Publish", "Review"]


def stepper(active: int) -> None:
    """The four stages as a line of nodes, the way the review itself is laid out."""
    dot, ring, bar = glyph("●", "(*)"), glyph("○", "( )"), glyph("━━━━", "----")
    parts = []
    for i, name in enumerate(STAGES):
        t = i / (len(STAGES) - 1)
        if i < active:
            parts.append(T.rgb(gradient_at(t), dot) + " " + c(name, "dim"))
        elif i == active:
            parts.append(T.rgb(gradient_at(t), dot, bold=True) + " " + T.rgb(gradient_at(t), name, bold=True))
        else:
            parts.append(c(ring + " " + name, "faint"))
        if i < len(STAGES) - 1:
            parts.append(T.rgb(gradient_at(t + 0.16), bar) if i < active else c(bar, "faint"))
    line = " ".join(parts)
    if width_of(line) + 2 > T.width:  # narrow terminal: only the stage that is on
        line = "%s %s" % (T.rgb(gradient_at(active / 3), dot, bold=True), c("%d/4 %s" % (active + 1, STAGES[active]), bold=True))
    if active:  # the first one sits right under the banner
        say()
    say("  " + line)
    say()


def panel(title: str, rows: list, color: str = "sky") -> None:
    """A rounded box with a title on its top edge."""
    tl, tr, bl, br, h, v = ("╭", "╮", "╰", "╯", "─", "│") if T.unicode else ("+", "+", "+", "+", "-", "|")
    inner = min(max([width_of(r) for r in rows] + [width_of(title) + 2]) + 2, T.width - 4)
    rule = h * max(inner - width_of(title) - 3, 0)
    say("  " + c(tl + h + " ", color) + c(title, color, bold=True) + c(" " + rule + tr, color))
    for row in rows:
        say("  %s %s %s" % (c(v, color), pad(clip_ansi(row, inner - 2), inner - 2), c(v, color)))
    say("  " + c(bl + h * inner + br, color))


def table(rows: list) -> list:
    """Label and value pairs as aligned lines."""
    size = max((width_of(k) for k, _ in rows), default=0)
    return ["%s  %s" % (c(pad(k, size), "dim"), v) for k, v in rows]


class Spinner:
    """`with Spinner("Uploading") as s:` shows the work while it runs and its outcome after."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, text: str) -> None:
        self.text = text
        self.done_text: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.live = T.out_tty and T.depth > 0 and T.unicode

    def update(self, text: str) -> None:
        self.text = text

    def __enter__(self) -> "Spinner":
        if self.live:
            sys.stdout.write("\x1b[?25l")
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        i = 0
        while not self._stop.is_set():
            frame = T.rgb(gradient_at((i % 20) / 19), self.FRAMES[i % len(self.FRAMES)], bold=True)
            sys.stdout.write("\r\x1b[2K  %s %s" % (frame, clip_ansi(self.text, T.width - 6)))
            sys.stdout.flush()
            i += 1
            self._stop.wait(0.08)

    def __exit__(self, kind, exc, tb) -> bool:
        self._stop.set()
        if self._thread:
            self._thread.join()
            sys.stdout.write("\r\x1b[2K\x1b[?25h")
            sys.stdout.flush()
        if kind is None:
            ok(self.done_text or self.text)
        return False


def clip_ansi(text: str, limit: int) -> str:
    """Cuts a coloured line to `limit` columns without counting or breaking its colour codes."""
    if width_of(text) <= limit:
        return text
    out, n, i = [], 0, 0
    while i < len(text) and n < limit - 1:
        m = ANSI_RE.match(text, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        out.append(text[i])
        n += width_of(text[i])
        i += 1
    return "".join(out) + ("\x1b[0m" if T.depth else "") + glyph("…", "~")


def bar(fraction: float, cols: int = 24) -> str:
    fraction = min(max(fraction, 0.0), 1.0)
    filled = int(round(fraction * cols))
    if not T.unicode:
        return "[" + "#" * filled + "." * (cols - filled) + "]"
    return T.gradient("━" * filled, bold=True, span=cols) + c("━" * (cols - filled), "faint")


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%d B" % n


def plural(n: int, noun: str) -> str:
    return "%s %s%s" % (format(n, ","), noun, "" if n == 1 else "s")


# ── asking ───────────────────────────────────────────────────────────────────


def read_key(fd: int) -> str:
    ch = os.read(fd, 1)
    if ch == b"\x1b":
        if not select.select([fd], [], [], 0.05)[0]:
            return "esc"
        seq = os.read(fd, 8)
        return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down", b"[5~": "pgup", b"[6~": "pgdn",
                b"[H": "home", b"[F": "end", b"[1~": "home", b"[4~": "end"}.get(seq, "")
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b"\x03":
        raise KeyboardInterrupt
    if ch in (b"\x04", b""):
        return "eof"
    return {b" ": "space"}.get(ch, ch.decode("utf-8", "ignore"))


def confirm(question: str, default: bool = True) -> bool:
    if not T.interactive:
        return default
    suffix = c("(Y/n)" if default else "(y/N)", "dim")
    while True:
        try:
            answer = input("  %s %s %s " % (c("?", "violet", bold=True), question, suffix)).strip().lower()
        except EOFError:
            say()
            return default
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def ask(question: str, default: str = "", secret: bool = False) -> str:
    label = "  %s %s" % (c("?", "violet", bold=True), c(question, bold=True))
    if default:
        label += " " + c("(%s)" % clip(default, max(T.width - width_of(question) - 12, 12)), "dim")
    try:
        answer = getpass.getpass(label + " ") if secret else input(label + " ")
    except EOFError:
        say()
        answer = ""
    return answer.strip() or default


def pick_many(title: str, items: list, checked: set, render) -> list | None:
    """A checklist driven by the arrow keys. Returns the chosen indexes, or None when cancelled.

    `render(item, width)` gives a row's title line and the line of detail under it.
    """
    fd = sys.stdin.fileno()
    chosen = set(checked)
    cursor, top, drawn = 0, 0, 0
    on, off, pointer = glyph("◉", "[x]"), glyph("◯", "[ ]"), glyph("❯", ">")
    keys = "  ".join("%s %s" % (c(k, "sky", bold=True), c(v, "dim")) for k, v in (
        (glyph("↑↓", "up/down"), "move"), ("space", "select"), ("a", "all"), ("n", "none"),
        ("enter", "confirm"), ("q", "cancel")))

    def draw() -> None:
        nonlocal drawn, top
        width = T.width
        visible = max(1, min(len(items), (T.rows - 7) // 2))
        top = min(max(top, cursor - visible + 1), cursor)
        top = max(0, min(top, len(items) - visible))
        lines = ["  " + c(title, bold=True), "  " + keys, ""]
        for i in range(top, top + visible):
            head, sub = render(items[i], width - 9)
            here = i == cursor
            box = c(on, "mint", bold=True) if i in chosen else c(off, "faint")
            mark = c(pointer, "pink", bold=True) if here else " "
            lines.append("  %s %s %s" % (mark, box, c(head, bold=True) if here else head))
            lines.append("  %s" % clip_ansi(" " * (3 + width_of(on)) + sub, width - 3))
        more = len(items) - visible
        foot = "%s selected" % len(chosen)
        if more > 0:
            foot += "  %s  showing %d-%d of %d" % (glyph("·", "-"), top + 1, top + visible, len(items))
        lines += ["", "  " + c(foot, "dim")]
        if drawn:
            sys.stdout.write("\x1b[%dF\x1b[J" % drawn)
        sys.stdout.write("\n".join(clip_ansi(line, width - 1) for line in lines) + "\n")
        sys.stdout.flush()
        drawn = len(lines)

    saved = termios.tcgetattr(fd)
    sys.stdout.write("\x1b[?25l")
    try:
        tty.setcbreak(fd)
        while True:
            draw()
            key = read_key(fd)
            if key in ("up", "k"):
                cursor = (cursor - 1) % len(items)
            elif key in ("down", "j"):
                cursor = (cursor + 1) % len(items)
            elif key in ("pgup", "home"):
                cursor = 0
            elif key in ("pgdn", "end"):
                cursor = len(items) - 1
            elif key in ("space", "x"):
                chosen.symmetric_difference_update({cursor})
            elif key == "a":
                chosen = set(range(len(items)))
            elif key == "n":
                chosen = set()
            elif key == "enter":
                break
            elif key in ("q", "esc", "eof"):
                chosen = None  # type: ignore[assignment]
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?25h")
        if drawn:  # the list gives way to a one-line summary written by the caller
            sys.stdout.write("\x1b[%dF\x1b[J" % drawn)
        sys.stdout.flush()
    return None if chosen is None else sorted(chosen)


# ═══════════════════════════════════════════════════════════════════ config ══


def config_path() -> Path:
    base = os.environ.get("MOM_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(str(Path.home()), ".config"), "mom")
    return Path(base) / "config.json"


def load_config() -> dict:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(config: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".part")
    # The file holds the upload key and a GitHub token: readable by its owner only, from the start.
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")
    os.replace(str(tmp), str(path))


def flow_settings(config: dict) -> dict:
    """Server and upload key: the environment wins over the config file."""
    saved = config.get("flow") or {}
    return {
        "server": (os.environ.get("MOM_FLOW_SERVER") or saved.get("server") or "").rstrip("/"),
        "token": os.environ.get("MOM_FLOW_TOKEN") or saved.get("token") or "",
    }


def normalize_server(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and not re.match(r"^https?://", url):
        url = "https://" + url
    if not re.match(r"^https?://[A-Za-z0-9.\-]+(:\d+)?(/.*)?$", url):
        raise Fail("That does not look like a server address: %r" % url, "It should be like https://flow.example.com")
    return url


# ════════════════════════════════════════════════════════════════════ http ══


class Api:
    """The Flow server's API."""

    def __init__(self, server: str, token: str = "") -> None:
        self.server = server.rstrip("/")
        self.token = token

    def headers(self, extra: dict | None = None) -> dict:
        h = {"User-Agent": "mom/%s" % __version__, "Accept": "application/json",
             # A free ngrok address answers browsers with a warning page first. This skips it.
             "ngrok-skip-browser-warning": "1"}
        if self.token:
            h["X-API-Key"] = self.token
        h.update(extra or {})
        return h

    def call(self, method: str, path: str, body=None, timeout: int = 60):
        data = None
        headers = self.headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.server + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            raise self.error(e.code, e.read()) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            raise unreachable(self.server, e) from None
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise Fail("%s did not answer like a Flow server." % self.server,
                       "Check the address with: mom flow login") from None

    def error(self, status: int, raw: bytes) -> Fail:
        message = "the server answered %d" % status
        try:
            payload = json.loads(raw.decode("utf-8"))
            if isinstance(payload.get("detail"), str):
                message = payload["detail"]
            elif isinstance(payload.get("detail"), list) and payload["detail"]:
                first = payload["detail"][0]
                message = "%s: %s" % (".".join(str(p) for p in first.get("loc", [])[1:]), first.get("msg", ""))
        except (ValueError, AttributeError):
            pass
        if status == 401:
            return Fail("Flow did not accept the upload key.", "Set it again with: mom flow login")
        if status == 413:
            return Fail("Too large for this Flow server: %s" % message)
        return Fail("Flow refused the request: %s" % message)

    def put(self, path: str, data: bytes, headers: dict, progress=None, timeout: int = 300) -> dict:
        """Sends bytes as a request body in pieces, calling `progress(sent, total)` as they go."""
        url = urllib.parse.urlsplit(self.server + path)
        conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(url.netloc, timeout=timeout)
        try:
            conn.putrequest("PUT", url.path + ("?" + url.query if url.query else ""))
            for key, value in self.headers(dict(headers, **{"Content-Length": str(len(data))})).items():
                conn.putheader(key, value)
            conn.endheaders()
            step = 64 * 1024
            for start in range(0, len(data), step):
                conn.send(data[start:start + step])
                if progress:
                    progress(min(start + step, len(data)), len(data))
            res = conn.getresponse()
            raw = res.read()
        except (OSError, http.client.HTTPException) as e:
            raise unreachable(self.server, e) from None
        finally:
            conn.close()
        if res.status >= 400:
            raise self.error(res.status, raw)
        return json.loads(raw.decode("utf-8"))


def unreachable(server: str, error: Exception) -> Fail:
    reason = str(getattr(error, "reason", error))
    if "CERTIFICATE_VERIFY_FAILED" in reason:
        return Fail("Python could not verify %s's certificate." % server,
                    "On macOS with python.org's Python, run its 'Install Certificates.command' once.")
    return Fail("Could not reach Flow at %s (%s)." % (server, reason), "Is the server running? Check with: mom flow status")


# ═════════════════════════════════════════════════════════════════════ git ══


def git(*args: str, cwd: str | None = None, check: bool = True, timeout: int = 120) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_OPTIONAL_LOCKS="0")
    try:
        done = subprocess.run(["git"] + list(args), cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        raise Fail("git is not installed.", "Install git, then try again.") from None
    except subprocess.TimeoutExpired:
        raise Fail("git %s took longer than %ds." % (args[0], timeout)) from None
    if check and done.returncode != 0:
        raise Fail("git %s failed: %s" % (args[0], done.stderr.decode("utf-8", "replace").strip()[:400]))
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 or check else ""


def git_ok(*args: str, cwd: str | None = None) -> bool:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return subprocess.run(["git"] + list(args), cwd=cwd, env=env, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def parse_remote(url: str) -> tuple:
    """(host, owner/name) from a remote URL in any of git's forms, or (None, None)."""
    url = url.strip()
    m = (re.match(r"^(?:ssh://)?(?:[^@/]+@)?([^:/]+)[:/](?:\d+/)?(.+?)(?:\.git)?/?$", url)
         if not re.match(r"^https?://", url) else
         re.match(r"^https?://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)(?:\.git)?/?$", url))
    if not m or url.startswith(("/", ".", "file:")):
        return None, None
    host, slug = m.group(1).lower(), m.group(2).strip("/")
    if not re.match(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)+$", slug):
        return None, None
    return host, slug


class Repo:
    """The checkout `mom` was run in, and what on it is not on the mainline yet."""

    def __init__(self, base: str | None = None, slug: str | None = None) -> None:
        if not git_ok("rev-parse", "--is-inside-work-tree"):
            raise Fail("This folder is not inside a git repository.", "cd into the repository you want to open a pull request for.")
        self.root = git("rev-parse", "--show-toplevel").strip()
        self.branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
        self.head = git("rev-parse", "HEAD", check=False).strip()
        if not self.head:
            raise Fail("This repository has no commits yet.")
        remotes = git("remote").split()
        self.remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
        self.host, self.slug = (None, None)
        if self.remote:
            self.host, self.slug = parse_remote(git("remote", "get-url", self.remote, check=False))
        if slug:
            self.host, self.slug = self.host or "github.com", slug
        self.name = self.slug or re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(self.root)).strip("-.") or "repository"
        self.web_url = "https://%s/%s" % (self.host, self.slug) if self.host and self.slug else None
        self.author = git("config", "user.name", check=False).strip() or os.environ.get("USER") or "unknown"
        self.base = base or self._default_base()
        self.base_ref = self._base_ref()
        self.fetched = False

    def _default_base(self) -> str:
        if self.remote:
            head = git("symbolic-ref", "--quiet", "--short", "refs/remotes/%s/HEAD" % self.remote, check=False).strip()
            if head.startswith(self.remote + "/"):
                return head[len(self.remote) + 1:]
            for name in ("main", "master", "develop", "trunk"):
                if git_ok("rev-parse", "--verify", "--quiet", "refs/remotes/%s/%s" % (self.remote, name)):
                    return name
        for name in ("main", "master", "develop", "trunk"):
            if git_ok("rev-parse", "--verify", "--quiet", "refs/heads/" + name):
                return name
        raise Fail("Could not tell which branch is the mainline.", "Name it: mom flow pr --base main")

    def _base_ref(self) -> str:
        if self.remote and git_ok("rev-parse", "--verify", "--quiet", "refs/remotes/%s/%s" % (self.remote, self.base)):
            return "%s/%s" % (self.remote, self.base)
        if git_ok("rev-parse", "--verify", "--quiet", "refs/heads/" + self.base):
            return self.base
        raise Fail("There is no branch called %r here or on %s." % (self.base, self.remote or "a remote"),
                   "Name the mainline: mom flow pr --base <branch>")

    def refresh_base(self) -> bool:
        """Fetches the mainline so the comparison is against what is on the remote now."""
        if not self.remote or not self.base_ref.startswith(self.remote + "/"):
            return True
        try:
            self.fetched = git_ok("fetch", "--quiet", "--no-tags", self.remote, self.base)
        except Exception:
            self.fetched = False
        return self.fetched

    def load(self) -> None:
        self.merge_base = git("merge-base", self.base_ref, "HEAD", check=False).strip()
        if not self.merge_base:
            raise Fail("%s and your branch have no commit in common." % self.base_ref)
        rng = "%s..HEAD" % self.merge_base
        self.commits = []
        for entry in git("log", "--reverse", "--format=%H%x1f%an%x1f%aI%x1f%s%x1e", rng).split("\x1e"):
            parts = entry.strip("\n").split("\x1f")
            if len(parts) == 4:
                self.commits.append({"sha": parts[0], "author": parts[1], "date": parts[2], "subject": parts[3]})
        self.additions = self.deletions = 0
        self.files = 0
        for line in git("diff", "--numstat", "-M", self.merge_base, "HEAD").splitlines():
            cols = line.split("\t")
            if len(cols) >= 3:
                self.files += 1
                self.additions += int(cols[0]) if cols[0].isdigit() else 0
                self.deletions += int(cols[1]) if cols[1].isdigit() else 0
        # Without rename detection a moved file is listed under both names, which is what
        # matching against the paths a session edited needs.
        self.changed = [p for p in git("-c", "core.quotepath=off", "diff", "--name-only", "--no-renames",
                                       self.merge_base, "HEAD").splitlines() if p]
        self.dirty = len([s for s in git("status", "--porcelain").splitlines() if s.strip()])

    def patch(self) -> str:
        """The diff from the merge base to HEAD, in the plain a/ b/ form whatever the user's git config says."""
        return git("-c", "core.quotepath=off", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
                   "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
                   "--src-prefix=a/", "--dst-prefix=b/", self.merge_base, "HEAD", timeout=300)

    def commit_body(self, sha: str) -> str:
        return git("log", "-1", "--format=%b", sha, check=False).strip()

    def worktrees(self) -> list:
        """Every checkout of this repository: sessions run in a worktree belong to it too."""
        paths = [line[len("worktree "):] for line in git("worktree", "list", "--porcelain", check=False).splitlines()
                 if line.startswith("worktree ")]
        return list(dict.fromkeys([self.root] + paths))


def default_title(repo: Repo) -> str:
    if len(repo.commits) == 1:
        return repo.commits[0]["subject"]
    words = re.sub(r"^[^/]+/", "", repo.branch or "") if "/" in (repo.branch or "") else (repo.branch or "")
    words = re.sub(r"[-_]+", " ", words).strip()
    if words and repo.branch != repo.base:
        return words[0].upper() + words[1:]
    return repo.commits[-1]["subject"]


# ══════════════════════════════════════════════════════════ agent sessions ══

CLAUDE_CODE, CODEX, OPENCODE, CURSOR, COPILOT = "Claude Code", "Codex", "OpenCode", "Cursor", "GitHub Copilot"
# The coding agents mom looks for sessions of, under the names --agents takes.
AGENTS = {"claude": CLAUDE_CODE, "codex": CODEX, "opencode": OPENCODE, "cursor": CURSOR, "copilot": COPILOT}

# Records the Flow server does not read. Leaving them behind makes the upload smaller and keeps
# copies of API requests and account ids on this machine.
SKIP_TYPES = frozenset({
    "api-request", "api-request-blob", "api-request-shape", "file-history-snapshot",
    "atis-latch", "session-owner", "mode", "permission-mode", "last-prompt", "tools-used", "queue-operation",
    "cost-state", "bridge-session",
})
# Kept from what Claude Code records beside a tool result, for Flow's Diff Trace: which lines an
# edit changed, the file as it was before, how much of a file a read showed. The rest of that
# record repeats the result itself and is left behind.
ORIGINAL_FILE_LIMIT = 400_000


def slim_tool_result(result):
    """The parts of a record's `toolUseResult` that Flow reads, or None when there are none."""
    if not isinstance(result, dict):
        return None
    kept = {}
    if result.get("agentId"):
        kept["agentId"] = result["agentId"]
    patch = result.get("structuredPatch")
    if isinstance(patch, list):
        kept["structuredPatch"] = [{k: h.get(k) for k in ("oldStart", "oldLines", "newStart", "newLines", "lines")}
                                   for h in patch if isinstance(h, dict)]
    for key in ("filePath", "type", "userModified", "replaceAll"):
        if result.get(key) not in (None, "", False):
            kept[key] = result[key]
    original = result.get("originalFile")
    if isinstance(original, str) and len(original) <= ORIGINAL_FILE_LIMIT:
        kept["originalFile"] = original
    elif "originalFile" in result and original is None and "structuredPatch" in kept:
        kept["originalFile"] = None
    seen = result.get("file")
    if isinstance(seen, dict):
        size = {k: seen[k] for k in ("filePath", "numLines", "startLine", "totalLines") if seen.get(k) is not None}
        if size:
            kept["file"] = size
    if result.get("interrupted"):
        kept["interrupted"] = True
    return kept or None
WRITE_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
# Messages the harness writes in the user's name. They are not prompts.
NOT_A_PROMPT = re.compile(r"^\s*<(local-command|command-|task-notification|system-reminder|bash-|user-prompt-submit-hook)")

# Credentials in well-known formats, replaced before a transcript leaves the machine. This is a
# safety net for the common cases, not a guarantee: a secret in a format of its own gets through.
SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.{0,8000}?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("slack-token", re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}")),
    ("stripe-key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("basic-auth-url", re.compile(r"(?<=://)[^\s/:@\"']{1,64}:[^\s/@\"']{3,128}(?=@[A-Za-z0-9.-]+)")),
]
# NAME=value where the name says it is a secret. The name stays, the value goes.
ENV_SECRET = re.compile(
    r"\b((?:[A-Z][A-Z0-9_]*)?(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|ACCESS_KEY|PRIVATE_KEY)[A-Z0-9_]*=[\"']?)"
    r"([^\s\"'$<>{}()\[\]]{8,})")


def redact(text: str) -> tuple:
    """Replaces credentials in a piece of text with a marker. Returns the text and how many it replaced."""
    count = 0
    for kind, pattern in SECRET_PATTERNS:
        text, n = pattern.subn("[REDACTED:%s]" % kind, text)
        count += n
    text, n = ENV_SECRET.subn(lambda m: m.group(1) + "[REDACTED:env]", text)
    return text, count + n


def scrub(value) -> tuple:
    """redact() over every string inside a JSON value. Working on the decoded strings, rather than
    on the JSON text, means an escape such as \\n next to a secret cannot hide it."""
    if isinstance(value, str):
        return redact(value) if len(value) >= 12 else (value, 0)
    if isinstance(value, list):
        total, out = 0, []
        for item in value:
            item, n = scrub(item)
            out.append(item)
            total += n
        return out, total
    if isinstance(value, dict):
        total = 0
        for key in list(value):
            value[key], n = scrub(value[key])
            total += n
        return value, total
    return value, 0


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(str(Path.home()), ".claude"))


def project_dir_name(path: str) -> str:
    """How Claude Code names a project's folder: the working directory with every other character a dash."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def records_of(path: Path, everything: bool = False):
    """The JSON records of a transcript. Unless `everything` is asked for, the copies of API
    requests, which are most of a file's bytes and nothing Flow reads, are skipped unparsed."""
    try:
        fh = open_text(path)
    except OSError:
        return
    with fh:
        for line in fh:
            if not line.strip() or (not everything and line.startswith('{"type":"api-request')):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def prompt_text(record: dict) -> str | None:
    """The text of a prompt the person typed, or None for anything else in a user record."""
    if record.get("type") != "user" or record.get("isMeta") or record.get("isSidechain"):
        return None
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip() or NOT_A_PROMPT.match(content):
        return None
    return content.strip()


class Session:
    """One agent session on disk, read just far enough to recognise it.

    This class reads Claude Code's. The other harnesses subclass it: each fills in the same
    fields from its own files, and says what to send to Flow for the session.
    """

    harness = CLAUDE_CODE

    def __init__(self, path: Path) -> None:
        self.path = path
        self.id = path.stem
        self.title = ""
        self.first_prompt = ""
        self.started = self.ended = ""
        self.cwd = ""
        self.branches: set = set()
        self.models: Counter = Counter()
        self.prompts = 0
        self.tool_calls = 0
        self.edited: set = set()
        self.size = 0
        self.subagent_files: list = []
        self.touched = 0
        self.reason = ""
        self.suggested = False

    def scan(self) -> "Session":
        ids: Counter = Counter()
        named = False  # the person renamed the session
        for record in records_of(self.path):
            kind = record.get("type")
            if kind == "custom-title" and record.get("customTitle"):
                self.title, named = record["customTitle"], True
            elif kind == "ai-title" and not named:
                self.title = record.get("aiTitle") or self.title
            elif kind == "summary" and not self.title:
                self.title = record.get("summary") or ""
            if record.get("sessionId") and kind in ("user", "assistant"):
                ids[record["sessionId"]] += 1
            ts = record.get("timestamp")
            if isinstance(ts, str) and kind in ("user", "assistant", "attachment", "system"):
                self.started = min(self.started or ts, ts)
                self.ended = max(self.ended, ts)
            if record.get("gitBranch"):
                self.branches.add(record["gitBranch"])
            if not self.cwd and record.get("cwd"):
                self.cwd = record["cwd"]
            text = prompt_text(record)
            if text:
                self.prompts += 1
                self.first_prompt = self.first_prompt or text
            if kind == "assistant":
                self._read_assistant(record, main=True)
        # A resumed session can carry another session's id in its file name.
        if ids and self.id not in ids:
            self.id = ids.most_common(1)[0][0]
        folder = self.path.with_suffix("") / "subagents"
        if folder.is_dir():
            self.subagent_files = sorted(p for p in folder.iterdir()
                                         if p.name.startswith("agent-") and p.name.endswith((".jsonl", ".meta.json")))
            for sub in self.subagent_files:
                if sub.suffix == ".jsonl":
                    for record in records_of(sub):
                        if record.get("type") == "assistant":
                            self._read_assistant(record, main=False)
        self.size = sum(p.stat().st_size for p in [self.path] + self.subagent_files)
        return self

    def _read_assistant(self, record: dict, main: bool) -> None:
        message = record.get("message") or {}
        if main and message.get("model") and message["model"] != "<synthetic>":
            self.models[message["model"]] += 1
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if main:
                    self.tool_calls += 1
                key = WRITE_TOOLS.get(block.get("name", ""))
                target = (block.get("input") or {}).get(key) if key else None
                if isinstance(target, str):
                    self.edited.add(target)

    @property
    def label(self) -> str:
        return self.title or " ".join(self.first_prompt.split()) or "Session %s" % self.id[:8]

    @property
    def model(self) -> str:
        return self.models.most_common(1)[0][0] if self.models else ""

    @property
    def subagents(self) -> int:
        return len([p for p in self.subagent_files if p.suffix == ".jsonl"])

    def files(self) -> list:
        return [self.path] + self.subagent_files

    def uploads(self) -> list:
        """What is sent to Flow for this session: its transcripts, and the hook collector's log when
        the session was run with `mom flow hooks` installed."""
        sent = [Upload(p.name, path=p, harness=self.harness) for p in self.files()]
        log = hook_log_of(self)
        if log is not None:
            sent.append(Upload("flow-hooks-%s.jsonl" % self.id, path=log, harness=self.harness))
        return sent


class Upload:
    """One file sent to Flow for a session.

    `path` is a transcript as the harness wrote it. `build` makes the file instead, for a
    harness that keeps its sessions in a database: it returns the JSON document to send.
    """

    def __init__(self, name: str, path: Path | None = None, build=None, harness: str = CLAUDE_CODE) -> None:
        self.name = name
        self.path = path
        self.build = build
        self.harness = harness

    def prepare(self, slim: bool, blank: bool) -> tuple:
        """(bytes to send, credentials replaced, size before any trimming)."""
        if self.path is not None:
            data, redactions = prepare_upload(self.path, slim, blank, self.harness)
            try:
                return data, redactions, self.path.stat().st_size
            except OSError:
                return data, redactions, len(data)
        document = self.build()
        if document is None:
            return b"", 0, 0
        whole = len(json.dumps(document, ensure_ascii=False))
        if self.name.endswith(".jsonl"):  # records, one to a line
            lines, redactions = [], 0
            for record in document:
                record = slim_record(self.harness, record) if slim else record
                if record is None:
                    continue
                record, n = scrub(record) if blank else (record, 0)
                redactions += n
                lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            return ("\n".join(lines) + "\n").encode("utf-8") if lines else b"", redactions, whole
        if slim:
            document = slim_document(self.harness, document)
        document, redactions = scrub(document) if blank else (document, 0)
        return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), redactions, whole


def parse_time(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def when(ts: str) -> str:
    """"today 14:02", "yesterday 09:10", "Nov 17", in local time."""
    moment = parse_time(ts)
    if not moment:
        return ""
    local = moment.astimezone()
    days = (datetime.now().astimezone().date() - local.date()).days
    if days == 0:
        return "today " + local.strftime("%H:%M")
    if days == 1:
        return "yesterday " + local.strftime("%H:%M")
    return local.strftime("%b %d").replace(" 0", " ")


def span(start: str, end: str) -> str:
    a, b = parse_time(start), parse_time(end)
    if not a or not b:
        return ""
    minutes = int((b - a).total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    return "%dm" % minutes if minutes < 60 else "%dh %02dm" % (minutes // 60, minutes % 60)


def inside(path: str, roots: list) -> bool:
    """Whether a working directory is one of the repository's checkouts, or a folder in one."""
    if not isinstance(path, str) or not path:
        return False
    real = os.path.realpath(path)
    return any(real == r or real.startswith(r + os.sep) for r in roots)


def claude_sessions(repo: Repo, roots: list) -> list:
    """The sessions Claude Code recorded while working in this repository."""
    projects = claude_home() / "projects"
    if not projects.is_dir():
        return []
    names = {project_dir_name(r) for r in roots} | {project_dir_name(p) for p in repo.worktrees()}
    found = {}
    for folder in sorted(projects.iterdir()):
        # A session started in a subfolder has the repository's folder name as a prefix of its own.
        if not folder.is_dir() or not any(folder.name == n or folder.name.startswith(n + "-") for n in names):
            continue
        for path in sorted(folder.glob("*.jsonl")):
            session = scanned(Session(path).scan, CLAUDE_CODE)
            # Opened and closed without a prompt or a tool call: nothing to attach.
            if session is None or not session.started or not (session.prompts or session.tool_calls):
                continue
            # The folder name alone cannot tell /work/app/api from /work/app-api. The session's own
            # working directory can.
            if session.cwd and not inside(session.cwd, roots):
                continue
            if not session.cwd and folder.name not in names:
                continue
            found[session.id] = session
    return list(found.values())


def find_sessions(repo: Repo, agents=None) -> list:
    """The sessions coding agents recorded while working in this repository, most relevant first.

    `agents` limits the search to those harnesses. Each harness keeps its sessions somewhere
    else and in its own format: see the *_sessions functions.
    """
    roots = [os.path.realpath(p) for p in repo.worktrees()]
    found = {}
    for harness, finder in FINDERS.items():
        if agents and harness not in agents:
            continue
        try:
            for session in finder(repo, roots):
                found.setdefault(session.id, session)
        except Exception:
            # One agent's store being unreadable (a locked database, a format from a version mom
            # has not met) must not hide the sessions the others recorded.
            continue
    sessions = list(found.values())
    changed = {os.path.realpath(os.path.join(root, p)) for root in roots for p in repo.changed}
    oldest = min((parse_time(k["date"]) for k in repo.commits if parse_time(k["date"])), default=None)
    for s in sessions:
        s.touched = len({os.path.realpath(p) for p in s.edited} & changed)
        ended = parse_time(s.ended)
        recent = bool(ended and oldest and ended >= oldest - timedelta(days=1))
        if s.touched:
            s.suggested = True
            s.reason = "edited %s of the changed files" % (s.touched if s.touched < len(repo.changed) else "all %d" % s.touched)
        elif repo.branch and repo.branch != repo.base and repo.branch in s.branches and recent:
            s.suggested = True
            s.reason = "worked on %s" % repo.branch
    sessions.sort(key=lambda s: s.ended, reverse=True)
    sessions.sort(key=lambda s: (not s.suggested, -s.touched))  # stable: recency orders the ties
    return sessions


def mention_skipped() -> None:
    """Says which session stores could not be read, so that a session missing from the list is no mystery."""
    for reason, n in SKIPPED.items():
        warn("Left out %d: %s." % (n, reason))
    SKIPPED.clear()


def which_agents(value: str | None):
    """The harnesses --agents names, or None for all of them."""
    if not value or value.strip().lower() == "all":
        return None
    chosen = set()
    for name in [n.strip().lower() for n in value.split(",") if n.strip()]:
        match = AGENTS.get(name) or next((h for h in AGENTS.values() if h.lower().replace(" ", "") == name.replace(" ", "").replace("-", "")), None)
        if not match:
            raise Fail("mom does not know an agent called %r." % name, "Choose from: %s" % ", ".join(AGENTS))
        chosen.add(match)
    return chosen


def by_agent(sessions: list) -> str:
    """"3 Claude Code, 1 Codex": how many sessions each harness recorded."""
    counts = Counter(s.harness for s in sessions)
    return ", ".join("%d %s" % (counts[h], h) for h in AGENTS.values() if counts[h])


def all_agents() -> str:
    names = list(AGENTS.values())
    return ", ".join(names[:-1]) + " and " + names[-1]


# ── what the other harnesses share ───────────────────────────────────────────


def stamp(value) -> str:
    """A time the way Claude Code writes it (2026-03-01T10:00:00.000Z), from an epoch in seconds
    or milliseconds or an ISO string in any offset. Sessions are put in order by these."""
    moment = None
    if isinstance(value, bool) or value is None or value == "":
        return ""
    if isinstance(value, str) and re.match(r"^\d{9,16}(\.\d+)?$", value.strip()):
        value = float(value)
    if isinstance(value, (int, float)):
        try:
            moment = datetime.fromtimestamp(value / 1000 if abs(value) > 1e11 else value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return ""
    elif isinstance(value, str):
        moment = parse_time(value.strip())
        if moment and moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
    if not moment:
        return ""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (moment.microsecond // 1000)


def file_time(path: Path) -> str:
    try:
        return stamp(path.stat().st_mtime)
    except OSError:
        return ""


def first_record(path: Path) -> dict:
    """The first JSON record of a file, without reading the rest of it."""
    try:
        with open_text(path) as fh:
            for line in fh:
                if line.strip():
                    record = json.loads(line)
                    return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def unzstd(path: Path):
    """The contents of a zstd-compressed file, or None when nothing here can unpack it."""
    try:
        from compression import zstd  # Python 3.14
        return zstd.decompress(path.read_bytes())
    except (ImportError, OSError, ValueError):
        pass
    exe = shutil.which("zstd") or shutil.which("unzstd")
    if not exe:
        return None
    try:
        done = subprocess.run([exe, "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def open_text(path: Path):
    """A transcript as lines of text. Codex compresses the rollouts it has not touched for a week."""
    if path.suffix == ".zst":
        data = unzstd(path)
        if data is None:
            raise OSError("zstd is not installed")
        return io.StringIO(data.decode("utf-8", "replace"))
    return path.open(encoding="utf-8", errors="replace")


@contextlib.contextmanager
def open_db(path: Path, copy_limit: int = 256 * 1024 * 1024):
    """A read-only look at a SQLite database that the program it belongs to may be writing.

    A database in write-ahead mode cannot always be opened read-only in place. Then a copy of it
    and its log is read instead, unless it is too large to copy for a look.
    """
    con, tmp = None, None
    uri = "file:%s?mode=ro" % urllib.parse.quote(str(path))
    try:
        try:
            con = sqlite3.connect(uri, uri=True, timeout=1.5)
            con.execute("select count(*) from sqlite_master").fetchone()
        except sqlite3.Error:
            if con is not None:
                con.close()
            if path.stat().st_size > copy_limit:
                # Too large to copy. Read the file as it stands, without its log: what was written
                # in the last moments may be missing, which beats not reading it at all.
                con = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=1.5)
                con.execute("select count(*) from sqlite_master").fetchone()
            else:
                tmp = tempfile.mkdtemp(prefix="mom-")
                for suffix in ("", "-wal", "-shm"):
                    source = Path(str(path) + suffix)
                    if source.exists():
                        shutil.copy2(str(source), os.path.join(tmp, path.name + suffix))
                con = sqlite3.connect(os.path.join(tmp, path.name), timeout=1.5)
        con.row_factory = sqlite3.Row
        yield con
    finally:
        if con is not None:
            con.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def as_json(value):
    """A JSON value that a store kept as text or as bytes, or None."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    if not isinstance(value, str):
        return value if isinstance(value, (dict, list)) else None
    try:
        return json.loads(value)
    except ValueError:
        return None


def json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def resolve_path(path, cwd: str) -> str:
    """A path a tool was given, made absolute against the directory the tool ran in."""
    path = str(path or "")
    if path.startswith("file://"):
        path = urllib.parse.unquote(path[len("file://"):])
    if not path or os.path.isabs(path) or not cwd:
        return path
    return os.path.normpath(os.path.join(cwd, path))


PATCH_FILE_RE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)


def patch_paths(patch: str, cwd: str) -> set:
    """The files an apply_patch envelope touches."""
    return {resolve_path(p, cwd) for p in PATCH_FILE_RE.findall(patch or "")}


# Session files that could not be read, counted by reason, for the commands to mention.
SKIPPED: Counter = Counter()


def scanned(read, agent: str):
    """What `read` returns, or None when the session is not in the shape its harness usually
    writes. One odd file is left out and counted; it does not hide the sessions beside it."""
    try:
        return read()
    except Exception:
        SKIPPED["%s sessions that could not be read" % agent] += 1
        return None


# ── Codex ────────────────────────────────────────────────────────────────────

# What Codex writes in the user's name. A user message that opens with one is not a prompt.
CODEX_INJECTED = re.compile(
    r"^\s*(# AGENTS\.md instructions|<(environment_context|user_instructions|turn_aborted|user_shell_command|"
    r"subagent_notification|skill|recommended_plugins|goal_context|codex_internal_context|hook_prompt|"
    r"agent_message_board_notification|external_\w+)[\s>]|Warning: |Another language model started to solve)", re.I)
CODEX_NAME_RE = re.compile(r"^rollout-.{19}-([0-9a-fA-F-]{36})(?:_[0-9a-fA-F-]{36})?\.jsonl(?:\.zst)?$")
# Records and fields of a rollout that Flow does not read: token counts, the model's instructions,
# reasoning kept only in encrypted form, and the terminal's second copy of every message and output.
CODEX_DROP_TYPES = frozenset({"world_state", "token_usage_record", "dynamic_tools_updated", "retained_context",
                              "security_risk_score", "realtime_item"})
CODEX_DROP_EVENTS = frozenset({"token_count", "task_started", "turn_started", "thread_settings_applied",
                               "thread_goal_updated"})
CODEX_KEEP_ITEMS = frozenset({"UserMessage", "SubAgentActivity", "CollabAgentToolCall"})
CODEX_OUTCOME_ITEMS = frozenset({"CommandExecution", "FileChange", "McpToolCall"})


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or os.path.join(str(Path.home()), ".codex"))


def codex_meta(record: dict) -> dict:
    """The session's metadata from a rollout's first line, in either layout the line has had."""
    payload = record.get("payload")
    if record.get("type") == "session_meta" and isinstance(payload, dict):
        return payload
    if "type" not in record and "payload" not in record and "id" in record and "timestamp" in record:
        return record
    return {}


def codex_parent(meta: dict) -> str:
    """The thread that started this one, for a subagent's rollout."""
    source = meta.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    spawn = sub.get("thread_spawn") if isinstance(sub, dict) and isinstance(sub.get("thread_spawn"), dict) else {}
    parent = spawn.get("parent_thread_id") or meta.get("parent_thread_id") or ""
    return str(parent) if parent and parent != meta.get("id") else ""


def codex_text(payload: dict) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content or [] if isinstance(p, dict) and isinstance(p.get("text"), str))


def codex_typed(payload: dict) -> str:
    """The typed part of a user-role message, or "" when Codex wrote all of it."""
    passthrough = payload.get("internal_chat_message_metadata_passthrough")
    kinds = passthrough.get("content_item_kinds") if isinstance(passthrough, dict) else None
    if isinstance(kinds, list) and kinds:
        return codex_text(payload) if all(str(k).startswith("user.") and k != "user.goal" for k in kinds) else ""
    text = codex_text(payload)
    return "" if CODEX_INJECTED.match(text) else text


class CodexSession(Session):
    """One Codex thread: a rollout file under ~/.codex/sessions, in any of its three layouts."""

    harness = CODEX

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        named = CODEX_NAME_RE.match(path.name)
        self.id = named.group(1) if named else path.name.split(".")[0]
        self.parent = ""
        self.repo_url = ""
        self.children: list = []

    def scan(self) -> "CodexSession":
        typed, plain, seen_meta = [], [], False
        for record in records_of(self.path, everything=True):
            kind, payload = record.get("type"), record.get("payload")
            if not isinstance(payload, dict):  # a rollout from before lines had an envelope
                if "record_type" in record:
                    continue
                kind, payload = ("session_meta", record) if codex_meta(record) else ("response_item", record)
            ts = stamp(record.get("timestamp")) if kind != "session_meta" or not seen_meta else ""
            if ts:
                self.started = min(self.started or ts, ts)
                self.ended = max(self.ended, ts)
            if kind == "session_meta":
                if seen_meta:  # a later one came with history copied from another thread
                    continue
                seen_meta = True
                self.id = str(payload.get("id") or self.id)
                self.cwd = payload.get("cwd") or ""
                git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
                if git.get("branch"):
                    self.branches.add(git["branch"])
                self.repo_url = git.get("repository_url") or ""
                self.parent = codex_parent(payload)
            elif kind == "turn_context":
                if payload.get("model"):
                    self.models[payload["model"]] += 1
                self.cwd = self.cwd or payload.get("cwd") or ""
            elif kind == "event_msg":
                item = payload.get("item") if payload.get("type") == "item_completed" else None
                item = item if isinstance(item, dict) else {}
                if payload.get("type") == "user_message":
                    typed.append(str(payload.get("message") or ""))
                elif item.get("type") == "UserMessage":
                    typed.append("\n".join(c.get("text", "") for c in item.get("content") or []
                                           if isinstance(c, dict) and c.get("type") == "text"))
                elif item.get("type") == "FileChange" and isinstance(item.get("changes"), dict):
                    self.edited.update(resolve_path(p, self.cwd) for p in item["changes"])
            elif kind == "response_item":
                item_type = payload.get("type")
                if item_type == "message" and payload.get("role") == "user":
                    plain.append(codex_typed(payload))
                elif item_type in ("function_call", "custom_tool_call", "local_shell_call"):
                    self.tool_calls += 1
                    self._edits(payload)
        prompts = [p.split("## My request for Codex:")[-1].strip() for p in (typed if any(typed) else plain)]
        prompts = [p for p in prompts if p]
        self.prompts = len(prompts)
        self.first_prompt = prompts[0] if prompts else ""
        self.size = self._size()
        return self

    def _edits(self, payload: dict) -> None:
        """Files a call patched: through apply_patch, or through a shell command that runs it."""
        args = payload.get("input") if payload.get("type") == "custom_tool_call" else payload.get("arguments")
        if payload.get("type") == "local_shell_call":
            args = payload.get("action")
        parsed = as_json(args) if isinstance(args, str) else args
        cwd = self.cwd
        texts = [args] if isinstance(args, str) else []
        if isinstance(parsed, dict):
            cwd = resolve_path(parsed.get("workdir") or parsed.get("working_directory") or "", self.cwd) or self.cwd
            self.cwd = self.cwd or cwd
            for key in ("input", "patch", "command", "cmd"):
                value = parsed.get(key)
                texts.append(" ".join(str(v) for v in value) if isinstance(value, list) else value)
        for text in texts:
            if isinstance(text, str) and "*** Begin Patch" in text:
                moved = re.match(r"\s*cd\s+(\S+)\s*&&", text)
                self.edited.update(patch_paths(text, resolve_path(moved.group(1).strip("'\""), cwd) if moved else cwd))

    def _size(self) -> int:
        total = 0
        for p in self.files():
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    @property
    def subagents(self) -> int:
        return len(self.children)

    def files(self) -> list:
        return [self.path] + self.children

    def uploads(self) -> list:
        # A compressed rollout is sent unpacked, under the name it had before Codex packed it.
        return [Upload(p.name[:-len(".zst")] if p.suffix == ".zst" else p.name, path=p, harness=CODEX)
                for p in self.files()]


def codex_titles() -> dict:
    """Names people gave their Codex threads. The index is append-only: the last entry for an id wins."""
    titles = {}
    for record in records_of(codex_home() / "session_index.jsonl", everything=True):
        if record.get("id") and record.get("thread_name"):
            titles[str(record["id"])] = str(record["thread_name"])
    return titles


def codex_sessions(repo: Repo, roots: list) -> list:
    """The Codex threads that ran in this repository, with the rollouts of the threads they started."""
    home = codex_home()
    paths = []
    if (home / "sessions").is_dir():
        paths += sorted((home / "sessions").rglob("rollout-*.jsonl*"))
    if (home / "archived_sessions").is_dir():
        paths += sorted((home / "archived_sessions").glob("rollout-*.jsonl*"))
    found, children = {}, {}
    for path in paths:
        if path.suffix == ".zst" and Path(str(path)[:-len(".zst")]).exists():
            continue  # Codex keeps the plain file when both are there
        if path.suffix not in (".jsonl", ".zst"):
            continue
        meta = codex_meta(first_record(path))
        if not meta:
            if path.suffix == ".zst":
                SKIPPED["Codex sessions compressed with zstd, which is not installed here"] += 1
            continue
        cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else ""
        git = meta.get("git") if isinstance(meta.get("git"), dict) else {}
        remote = git.get("repository_url") if isinstance(git.get("repository_url"), str) else ""
        if cwd:
            if not inside(cwd, roots):
                continue
        elif not (repo.slug and parse_remote(remote) == (repo.host, repo.slug)):
            continue  # the oldest rollouts do not say where they ran, only which repository it was
        parent = codex_parent(meta)
        if parent:
            children.setdefault(parent, []).append(path)
            continue
        session = scanned(CodexSession(path).scan, CODEX)
        # Opened and closed without a prompt or a tool call: nothing to attach.
        if session is None or not (session.prompts or session.tool_calls):
            continue
        session.started = session.started or stamp(meta.get("timestamp")) or file_time(path)
        session.ended = session.ended or file_time(path)
        # A thread that was reverted has one file per revert. The last written is the one it is now.
        found[session.id] = session
    titles = codex_titles() if found else {}
    for session in found.values():
        session.title = titles.get(session.id, "")
        queue = [session.id]
        while queue:
            for child in children.get(queue.pop(0), []):
                kid = scanned(CodexSession(child).scan, CODEX)
                if kid is None:
                    continue
                session.children.append(child)
                session.edited |= kid.edited  # a subagent's edits are the session's
                queue.append(kid.id)
        session.size = session._size()
    return list(found.values())


def slim_codex(record: dict):
    """A rollout record without what Flow does not read, or None to leave the record out."""
    kind, payload = record.get("type"), record.get("payload")
    if not isinstance(payload, dict):
        return None if "record_type" in record else {k: v for k, v in record.items()
                                                    if k not in ("instructions", "encrypted_content")}
    if kind in CODEX_DROP_TYPES:
        return None
    if kind == "session_meta":
        payload = {k: v for k, v in payload.items() if k not in ("base_instructions", "instructions", "dynamic_tools")}
    elif kind == "turn_context":
        payload = {k: payload[k] for k in ("turn_id", "cwd", "model") if k in payload}
    elif kind == "compacted":
        payload = {k: v for k, v in payload.items() if k != "replacement_history"}
    elif kind == "event_msg":
        if payload.get("type") in CODEX_DROP_EVENTS:
            return None
        if payload.get("type") == "item_completed":
            item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
            if item.get("type") in CODEX_OUTCOME_ITEMS:
                # The output is in the call's own record. Only how the call ended is needed from here.
                item = {k: item[k] for k in ("type", "id", "exit_code", "status") if k in item}
            elif item.get("type") not in CODEX_KEEP_ITEMS:
                return None
            payload = dict(payload, item=item)
    elif kind == "response_item":
        if payload.get("type") in ("ghost_snapshot", "compaction", "compaction_summary", "context_compaction"):
            return None
        if payload.get("type") == "message" and payload.get("role") in ("developer", "system"):
            return None
        payload = {k: v for k, v in payload.items() if k != "encrypted_content"}
    return {k: v for k, v in dict(record, payload=payload).items() if k != "metadata" or kind == "response_item"}

# ── OpenCode ─────────────────────────────────────────────────────────────────
#
# OpenCode keeps sessions in a SQLite database, so there is no transcript file to send. mom reads
# the session out and sends it in the shape `opencode export` prints, which is what Flow reads.
# Three layouts are in use: JSON files (before 1.2), the `session` / `message` / `part` tables
# (1.x), and `session_v2` / `session_message` / `session_part` (2.x). A database that was
# upgraded still has the 1.x tables, filled, so only the newest layout in a database is read.

OPENCODE_EDITS = {"edit": "filePath", "write": "filePath", "multiedit": "filePath"}
# Parts of a message that are bookkeeping for OpenCode itself.
OPENCODE_DROP_PARTS = frozenset({"step-start", "step-finish", "snapshot", "patch", "retry"})


def opencode_data() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(str(Path.home()), ".local", "share")
    return Path(base) / "opencode"


def opencode_databases() -> list:
    """Every OpenCode database here: `opencode.db`, or `opencode-<channel>.db` for a preview build."""
    data = opencode_data()
    named = os.environ.get("OPENCODE_DB")
    if named and named != ":memory:":
        path = Path(named) if os.path.isabs(named) else data / named
        return [path] if path.is_file() else []
    return sorted(p for p in data.glob("opencode*.db") if p.is_file()) if data.is_dir() else []


def opencode_title(title) -> str:
    """A session's title, unless it is the placeholder OpenCode gives a session nobody named."""
    title = str(title or "").strip()
    return "" if title.startswith(("New session - ", "Child session - ")) else title


class OpenCodeSession(Session):
    """One OpenCode session, read out of its database or its JSON files."""

    harness = OPENCODE

    def __init__(self, source: Path, info: dict, layout: str) -> None:
        super().__init__(source)
        self.id = str(info["id"])
        self.layout = layout  # "v2", "v1" or "files"
        self.title = opencode_title(info.get("title"))
        self.cwd = str(info.get("directory") or "")
        self.started = stamp(info.get("created"))
        self.ended = stamp(info.get("updated")) or self.started
        self.children: list = []

    def read(self, exports: list) -> "OpenCodeSession":
        """Fills in what the picker shows from the session's export and its subagents' exports."""
        for index, export in enumerate(exports):
            main = index == 0
            for message in export.get("messages") or []:
                info = message.get("info") if isinstance(message.get("info"), dict) else message
                parts = message.get("parts") if isinstance(message.get("parts"), list) else message.get("content") or []
                role = info.get("role") or info.get("type")
                self.size += len(json.dumps(message, ensure_ascii=False))
                if not main and role != "assistant":
                    continue
                if role == "user":
                    typed = [p["text"] for p in parts if isinstance(p, dict) and p.get("type") == "text"
                             and isinstance(p.get("text"), str) and not p.get("synthetic") and not p.get("ignored")]
                    text = "\n\n".join(typed) if "info" in message else str(info.get("text") or "")
                    if text.strip():
                        self.prompts += 1
                        self.first_prompt = self.first_prompt or text.strip()
                elif role == "assistant":
                    model = info.get("model") if isinstance(info.get("model"), dict) else {}
                    name = info.get("modelID") or model.get("modelID") or model.get("id")
                    if main and name:
                        self.models[name] += 1
                    for part in parts:
                        if isinstance(part, dict) and part.get("type") == "tool":
                            self.tool_calls += 1 if main else 0
                            self._edits(part)
        return self

    def _edits(self, part: dict) -> None:
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
        tool = part.get("tool") or part.get("name") or ""
        if tool in ("apply_patch", "patch"):
            self.edited |= patch_paths(str(tool_input.get("patchText") or ""), self.cwd)
        elif tool in OPENCODE_EDITS:
            target = tool_input.get("filePath") or tool_input.get("path")
            if isinstance(target, str):
                self.edited.add(resolve_path(target, self.cwd))

    @property
    def subagents(self) -> int:
        return len(self.children)

    def files(self) -> list:
        return [self.path]

    def uploads(self) -> list:
        return [Upload("opencode-%s.json" % sid, build=lambda sid=sid: opencode_export(self.path, self.layout, sid),
                       harness=OPENCODE) for sid in [self.id] + self.children]


def opencode_layout(con) -> str:
    tables = {row[0] for row in con.execute("select name from sqlite_master where type = 'table'")}
    return "v2" if "session_v2" in tables else "v1" if "session" in tables else ""


def opencode_rows(con, layout: str) -> list:
    """Every session in a database as {id, parent, directory, title, version, created, updated}."""
    table = "session_v2" if layout == "v2" else "session"
    rows = con.execute("select id, parent_id, directory, title, version, time_created, time_updated from %s" % table)
    return [{"id": r[0], "parent": r[1], "directory": r[2], "title": r[3], "version": r[4],
             "created": r[5], "updated": r[6]} for r in rows]


def opencode_export_db(con, layout: str, session_id: str):
    """One session out of a database, as `opencode export` would print it."""
    table = "session_v2" if layout == "v2" else "session"
    row = con.execute("select id, parent_id, project_id, directory, title, version, time_created, time_updated "
                      "from %s where id = ?" % table, (session_id,)).fetchone()
    if row is None:
        return None
    info = {"id": row[0], "projectID": row[2], "title": row[4] or "", "version": row[5],
            "time": {"created": row[6], "updated": row[7]}}
    if row[1]:
        info["parentID"] = row[1]
    if layout == "v2":
        info["location"] = {"directory": row[3]}
        parts: dict = {}
        for message_id, data in con.execute(
                "select message_id, data from session_part where session_id = ? order by message_id, ordinal", (session_id,)):
            item = as_json(data)
            if isinstance(item, dict):
                parts.setdefault(message_id, []).append(item)
        messages = []
        for message_id, kind, data in con.execute(
                "select id, type, data from session_message where session_id = ? order by seq", (session_id,)):
            message = as_json(data)
            if not isinstance(message, dict):
                continue
            inline = message.get("content") if isinstance(message.get("content"), list) else []
            message = dict(message, id=message_id, type=kind)
            if kind == "assistant":
                # Content lives in session_part; a session carried over from 1.x keeps it inline.
                message["content"] = parts.get(message_id, []) + inline
            messages.append(message)
        return {"info": info, "messages": messages}
    info["directory"] = row[3]
    parts = {}
    for part_id, message_id, data in con.execute(
            "select id, message_id, data from part where session_id = ? order by message_id, id", (session_id,)):
        item = as_json(data)
        if isinstance(item, dict):
            parts.setdefault(message_id, []).append(dict(item, id=part_id, sessionID=session_id, messageID=message_id))
    messages = []
    for message_id, data in con.execute(
            "select id, data from message where session_id = ? order by time_created, id", (session_id,)):
        message = as_json(data)
        if isinstance(message, dict):
            messages.append({"info": dict(message, id=message_id, sessionID=session_id),
                             "parts": parts.get(message_id, [])})
    return {"info": info, "messages": messages}


def opencode_export_files(storage: Path, session_id: str):
    """One session out of the JSON files OpenCode wrote before it had a database."""
    info = next((json_file(p) for p in storage.glob("session/*/%s.json" % session_id)), None)
    if not isinstance(info, dict):
        return None
    messages = [m for m in (json_file(p) for p in (storage / "message" / session_id).glob("*.json")) if isinstance(m, dict)]
    messages.sort(key=lambda m: ((m.get("time") or {}).get("created") or 0, str(m.get("id"))))
    out = []
    for message in messages:
        parts = [p for p in (json_file(f) for f in (storage / "part" / str(message.get("id"))).glob("*.json"))
                 if isinstance(p, dict)]
        parts.sort(key=lambda p: str(p.get("id")))
        out.append({"info": message, "parts": parts})
    return {"info": info, "messages": out}


def opencode_export(source: Path, layout: str, session_id: str):
    if layout == "files":
        return opencode_export_files(source, session_id)
    with open_db(source) as con:
        return opencode_export_db(con, layout, session_id)


def opencode_family(rows: list, session_id: str) -> list:
    """The sessions a session started as subagents, and the ones those started."""
    kids, queue = [], [session_id]
    while queue:
        parent = queue.pop(0)
        for row in rows:
            if row["parent"] == parent and row["id"] not in kids:
                kids.append(row["id"])
                queue.append(row["id"])
    return kids


def opencode_sessions(repo: Repo, roots: list) -> list:
    """The OpenCode sessions that ran in this repository."""
    found = {}
    for db in opencode_databases():
        try:
            with open_db(db) as con:
                layout = opencode_layout(con)
                if not layout:
                    continue
                rows = opencode_rows(con, layout)
                for row in rows:
                    if row["parent"] or row["id"] in found or not inside(row["directory"] or "", roots):
                        continue
                    def read(row=row):
                        session = OpenCodeSession(db, row, layout)
                        session.children = opencode_family(rows, session.id)
                        return session.read([e for e in (opencode_export_db(con, layout, sid)
                                                         for sid in [session.id] + session.children) if e])
                    session = scanned(read, OPENCODE)
                    if session is not None and (session.prompts or session.tool_calls):
                        found[session.id] = session
        except (sqlite3.Error, OSError):
            SKIPPED["OpenCode databases that could not be opened"] += 1
    storage = opencode_data() / "storage"
    if (storage / "session").is_dir():
        infos = [i for i in (json_file(p) for p in sorted(storage.glob("session/*/*.json"))) if isinstance(i, dict) and i.get("id")]
        rows = [{"id": i["id"], "parent": i.get("parentID"), "directory": i.get("directory"), "title": i.get("title"),
                 "version": i.get("version"), "created": (i.get("time") or {}).get("created"),
                 "updated": (i.get("time") or {}).get("updated")} for i in infos]
        for row in rows:
            if row["parent"] or row["id"] in found or not inside(row["directory"] or "", roots):
                continue
            def read(row=row):
                session = OpenCodeSession(storage, row, "files")
                session.children = opencode_family(rows, session.id)
                return session.read([e for e in (opencode_export_files(storage, sid)
                                                 for sid in [session.id] + session.children) if e])
            session = scanned(read, OPENCODE)
            if session is not None and (session.prompts or session.tool_calls):
                found[session.id] = session
    return list(found.values())


def slim_opencode(document):
    """An export without OpenCode's own bookkeeping: snapshots, token counts, per-turn diffs."""
    if not isinstance(document, dict):
        return document
    messages = []
    for message in document.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if isinstance(message.get("info"), dict):  # 1.x: {info, parts}
            info = {k: v for k, v in message["info"].items() if k not in ("system", "tools", "summary", "tokens", "cost")}
            parts = [slim_opencode_part(p) for p in message.get("parts") or []
                     if isinstance(p, dict) and p.get("type") not in OPENCODE_DROP_PARTS]
            messages.append({"info": info, "parts": parts})
        else:  # 2.x: a typed message with its content inline
            message = {k: v for k, v in message.items() if k not in ("tokens", "cost", "native", "metadata")}
            if isinstance(message.get("content"), list):
                message["content"] = [slim_opencode_part(p) for p in message["content"] if isinstance(p, dict)]
            if message.get("type") != "idle":
                messages.append(message)
    info = document.get("info") if isinstance(document.get("info"), dict) else {}
    keep = ("id", "parentID", "projectID", "directory", "location", "title", "version", "time", "model")
    return {"info": {k: info[k] for k in keep if k in info}, "messages": messages}


def slim_opencode_part(part: dict) -> dict:
    part = {k: v for k, v in part.items() if k not in ("native", "metadata")}
    state = part.get("state")
    if isinstance(state, dict):
        meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
        # The output is in `output`; from the rest only the exit status and the subagent link are read.
        kept = {k: meta[k] for k in ("exit", "sessionId", "sessionID") if k in meta}
        part["state"] = dict({k: v for k, v in state.items() if k not in ("metadata", "attachments")}, metadata=kept)
    return part

# ── Cursor ───────────────────────────────────────────────────────────────────
#
# Cursor keeps one conversation in up to three places, under the same id:
#
#   the editor's database    <user data>/User/globalStorage/state.vscdb       SQLite
#   the CLI's store          ~/.cursor/chats/<md5 of the path>/<id>/store.db  SQLite
#   an agent transcript      ~/.cursor/projects/<path>/agent-transcripts/     JSONL
#
# Only the first two record what a tool call returned, so they are preferred: a transcript alone
# cannot show whether the tests passed. Neither database is a file Flow can read, so mom writes
# the conversation out as one JSON document.

CURSOR_EDIT_TOOLS = frozenset({
    "write", "strreplace", "multistrreplace", "delete", "applypatch", "editnotebook",
    "edit_file", "edit_file_v2", "search_replace", "multiedit", "reapply", "edit_notebook", "delete_file",
    "apply_patch", "write_file",
})
CURSOR_PATH_KEYS = ("path", "file_path", "filePath", "target_file", "targetFile", "relativeWorkspacePath",
                    "relative_workspace_path")
CURSOR_STAMP_RE = re.compile(
    r"<timestamp>\s*\w+,\s+(\w+)\s+(\d{1,2}),\s+(\d{4}),\s+(\d{1,2}):(\d{2})\s*([AP]M)\s*"
    r"\(UTC([+-]\d{1,2})(?::(\d{2}))?\)\s*</timestamp>", re.I)
CURSOR_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)
CURSOR_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# What Flow reads of a conversation in the editor's database. The rest (editor state, context,
# checkpoints, code blocks) stays on this machine.
CURSOR_COMPOSER_KEYS = ("_v", "composerId", "name", "createdAt", "lastUpdatedAt", "unifiedMode", "modelConfig",
                        "workspaceIdentifier", "trackedGitRepos", "subagentInfo")
CURSOR_BUBBLE_KEYS = ("_v", "bubbleId", "type", "text", "createdAt", "timingInfo", "thinking", "modelInfo")
CURSOR_TOOL_KEYS = ("tool", "toolCallId", "name", "rawArgs", "params", "result", "status", "error", "userDecision")


def cursor_home() -> Path:
    return Path(str(Path.home())) / ".cursor"


def cursor_user_dirs() -> list:
    """Where the editor keeps its data: one folder per operating system, plus a server's."""
    home = str(Path.home())
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    candidates = [os.path.join(home, "Library", "Application Support", "Cursor", "User"),
                  os.path.join(config, "Cursor", "User"),
                  os.path.join(home, ".cursor-server", "data", "User")]
    return [Path(p) for p in candidates if os.path.isdir(p)]


def cursor_time(text: str) -> str:
    """The time in a prompt's <timestamp> tag: the only time a transcript has."""
    m = CURSOR_STAMP_RE.search(text or "")
    if not m or m.group(1)[:3].lower() not in CURSOR_MONTHS:
        return ""
    hour = int(m.group(4)) % 12 + (12 if m.group(6).upper() == "PM" else 0)
    offset = timedelta(hours=abs(int(m.group(7))), minutes=int(m.group(8) or 0))
    try:
        moment = datetime(int(m.group(3)), CURSOR_MONTHS.index(m.group(1)[:3].lower()) + 1, int(m.group(2)), hour,
                          int(m.group(5)), tzinfo=timezone(-offset if m.group(7).startswith("-") else offset))
    except ValueError:
        return ""
    return stamp(moment.isoformat())


def cursor_prompt(text: str) -> str:
    """What the person typed, out of a user message as Cursor hands it to the model."""
    queries = CURSOR_QUERY_RE.findall(text or "")
    if queries:
        typed = "\n\n".join(q.strip() for q in queries if q.strip())
        return "" if typed.startswith("Briefly inform the user about the task result") else typed
    rest = CURSOR_STAMP_RE.sub("", text or "").strip()
    return "" if re.match(r"^<[a-z_]+>", rest) else rest


def cursor_blocks(content) -> list:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


class CursorSession(Session):
    """One Cursor conversation, from whichever of its stores says the most."""

    harness = CURSOR

    def __init__(self, source: Path, session_id: str, store: str) -> None:
        super().__init__(source)
        self.id = session_id
        self.store = store  # "editor", "cli" or "transcript"
        self.children: list = []  # for a transcript: its subagents' files; for the editor: their ids
        self.model_hint = ""

    def call(self, name: str, args) -> None:
        """Counts a tool call and notes the file it changed, if it changed one."""
        self.tool_calls += 1
        args = args if isinstance(args, dict) else {}
        if str(name).lower() in CURSOR_EDIT_TOOLS:
            target = next((args[k] for k in CURSOR_PATH_KEYS if isinstance(args.get(k), str)), None)
            if target:
                self.edited.add(resolve_path(target, self.cwd))
            if isinstance(args.get("patch"), str):
                self.edited |= patch_paths(args["patch"], self.cwd)

    def said(self, text: str, at: str = "") -> None:
        """Counts a user message, if a person typed it."""
        typed = cursor_prompt(text)
        when_sent = at or cursor_time(text)
        if when_sent:
            self.started = min(self.started or when_sent, when_sent)
            self.ended = max(self.ended, when_sent)
        if typed:
            self.prompts += 1
            self.first_prompt = self.first_prompt or typed

    @property
    def subagents(self) -> int:
        return len(self.children)

    def files(self) -> list:
        return [self.path] + [c for c in self.children if isinstance(c, Path)]

    def uploads(self) -> list:
        if self.store == "editor":
            ids = [(self.id, None)] + [(child, self.id) for child in self.children]
            return [Upload("cursor-%s.json" % cid, harness=CURSOR,
                           build=lambda cid=cid, parent=parent: cursor_editor_export(self.path, cid, self.cwd, parent))
                    for cid, parent in ids]
        if self.store == "cli":
            return [Upload("cursor-%s.json" % self.id, harness=CURSOR,
                           build=lambda: cursor_cli_export(self.path, self.cwd))]
        head = {"type": "flow_session", "harness": CURSOR, "session_id": self.id, "cwd": self.cwd,
                "title": self.title, "model": self.model_hint, "started_at": self.started, "ended_at": self.ended}
        out = [Upload("cursor-%s.jsonl" % self.id, harness=CURSOR,
                      build=lambda: [head] + list(records_of(self.path, everything=True)))]
        for child in self.children:
            kid = dict(head, session_id=child.stem, parent_id=self.id, title="", ended_at=file_time(child))
            out.append(Upload("cursor-%s.jsonl" % child.stem, harness=CURSOR,
                              build=lambda kid=kid, child=child: [kid] + list(records_of(child, everything=True))))
        return out


# ---- the editor's database --------------------------------------------------

def cursor_key_range(con, prefix: str):
    """Rows of the editor's key-value table whose key starts with `prefix`, found through its index."""
    return con.execute("select key, value from cursorDiskKV where key >= ? and key < ?",
                       (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)))


def cursor_bubbles(con, composer: dict) -> list:
    """A conversation's messages in order. The order is a list on the conversation, not the row order:
    rows that the list does not name are left over from edits and rewinds."""
    cid = composer.get("composerId")
    headers = composer.get("fullConversationHeadersOnly") or []
    log = composer.get("headerLog") if isinstance(composer.get("headerLog"), dict) else {}
    if not headers and log.get("count"):
        for n in range(int(log.get("chunkCount") or 0)):
            row = con.execute("select value from cursorDiskKV where key = ?",
                              ("composerConvHeaders:%s:%06d" % (cid, n),)).fetchone()
            chunk = as_json(row[0]) if row else None
            headers += chunk if isinstance(chunk, list) else []
    if not headers:  # the oldest conversations hold their messages themselves
        return [b for b in composer.get("conversation") or [] if isinstance(b, dict)]
    rows = {}
    for key, value in cursor_key_range(con, "bubbleId:%s:" % cid):
        bubble = as_json(value)
        if isinstance(bubble, dict):
            rows[key.rsplit(":", 1)[-1]] = bubble
    out = []
    for header in headers:
        bubble = rows.get(header.get("bubbleId")) if isinstance(header, dict) else None
        if bubble is not None:
            out.append(dict(bubble, type=bubble.get("type") or header.get("type")))
    return out


def cursor_composer_cwd(composer: dict, roots: list) -> str:
    """The workspace folder a conversation belongs to, if it is one of this repository's checkouts."""
    workspace = composer.get("workspaceIdentifier") if isinstance(composer.get("workspaceIdentifier"), dict) else {}
    uri = workspace.get("uri") if isinstance(workspace.get("uri"), dict) else {}
    candidates = [uri.get("fsPath"), uri.get("path")]
    candidates += [r.get("repoPath") for r in composer.get("trackedGitRepos") or [] if isinstance(r, dict)]
    return next((str(c) for c in candidates if c and inside(str(c), roots)), "")


def cursor_bubble_time(bubble: dict) -> str:
    if bubble.get("createdAt"):
        return stamp(bubble["createdAt"])
    timing = bubble.get("timingInfo") if isinstance(bubble.get("timingInfo"), dict) else {}
    for key in ("clientRpcSendTime", "clientStartTime", "clientSettleTime", "clientEndTime"):
        if isinstance(timing.get(key), (int, float)) and timing[key] > 1e12:
            return stamp(timing[key])
    return ""


def cursor_workspace_ids(user_dir: Path, roots: list) -> dict:
    """Conversation id -> folder, from the per-workspace lists older builds of the editor kept."""
    out = {}
    storage = user_dir / "workspaceStorage"
    if not storage.is_dir():
        return out
    for folder in storage.iterdir():
        where = json_file(folder / "workspace.json")
        uri = where.get("folder") if isinstance(where, dict) else None
        if not isinstance(uri, str) or not uri.startswith("file://"):
            continue
        path = urllib.parse.unquote(urllib.parse.urlsplit(uri).path)
        if not inside(path, roots) or not (folder / "state.vscdb").is_file():
            continue
        try:
            with open_db(folder / "state.vscdb") as con:
                row = con.execute("select value from ItemTable where key = 'composer.composerData'").fetchone()
        except (sqlite3.Error, OSError):
            continue
        listed = as_json(row[0]) if row else None
        for entry in (listed.get("allComposers") or []) if isinstance(listed, dict) else []:
            if isinstance(entry, dict) and entry.get("composerId"):
                out[str(entry["composerId"])] = path
        for cid in (listed.get("selectedComposerIds") or []) if isinstance(listed, dict) else []:
            out.setdefault(str(cid), path)
    return out


def cursor_editor_sessions(roots: list) -> dict:
    found = {}
    for user_dir in cursor_user_dirs():
        db = user_dir / "globalStorage" / "state.vscdb"
        if not db.is_file():
            continue
        try:
            listed = cursor_workspace_ids(user_dir, roots)
            # The database can run to gigabytes: never copy it, only read it where it is.
            with open_db(db, copy_limit=0) as con:
                for key, value in cursor_key_range(con, "composerData:"):
                    cid = key.split(":", 1)[1]
                    raw = bytes(value).decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else value
                    # Most conversations belong to other projects. Their rows are not even parsed.
                    if not isinstance(raw, str) or (cid not in listed and not any(r in raw for r in roots)):
                        continue
                    composer = as_json(raw)
                    if not isinstance(composer, dict) or composer.get("subagentInfo"):
                        continue
                    cwd = scanned(lambda: cursor_composer_cwd(composer, roots), CURSOR) or listed.get(cid, "")
                    if not cwd:
                        continue
                    session = scanned(lambda: cursor_editor_session(con, db, cid, composer, cwd), CURSOR)
                    if session is not None and (session.prompts or session.tool_calls):
                        found[cid] = session
        except (sqlite3.Error, OSError):
            SKIPPED["Cursor's editor database, which could not be opened"] += 1
    return found


def cursor_editor_session(con, db: Path, cid: str, composer: dict, cwd: str) -> CursorSession:
    """One conversation in the editor's database, read far enough to list it."""
    session = CursorSession(db, cid, "editor")
    session.cwd, session.title = cwd, str(composer.get("name") or "")
    for repo_info in composer.get("trackedGitRepos") or []:
        for branch in (repo_info.get("branches") or []) if isinstance(repo_info, dict) else []:
            if isinstance(branch, dict) and isinstance(branch.get("branchName"), str):
                session.branches.add(branch["branchName"])
    kids = composer.get("subagentComposerIds") or composer.get("subComposerIds") or []
    session.children = [k for k in kids if isinstance(k, str)]
    cursor_read_bubbles(session, cursor_bubbles(con, composer), main=True)
    for kid in session.children:
        row = con.execute("select value from cursorDiskKV where key = ?", ("composerData:" + kid,)).fetchone()
        child = as_json(row[0]) if row else None
        if isinstance(child, dict):
            cursor_read_bubbles(session, cursor_bubbles(con, child), main=False)
    session.started = session.started or stamp(composer.get("createdAt"))
    session.ended = session.ended or stamp(composer.get("lastUpdatedAt")) or session.started
    return session


def cursor_read_bubbles(session: CursorSession, bubbles: list, main: bool) -> None:
    before = session.tool_calls
    for bubble in bubbles:
        session.size += len(str(bubble.get("text") or "")) + len(json.dumps(bubble.get("toolFormerData") or ""))
        at = cursor_bubble_time(bubble)
        if at:
            session.started = min(session.started or at, at)
            session.ended = max(session.ended, at)
        if bubble.get("type") == 1:
            if main and str(bubble.get("text") or "").strip():
                session.prompts += 1
                session.first_prompt = session.first_prompt or str(bubble["text"]).strip()
            continue
        model = (bubble.get("modelInfo") or {}).get("modelName") if isinstance(bubble.get("modelInfo"), dict) else None
        if main and model and model != "default":
            session.models[model] += 1
        former = bubble.get("toolFormerData") if isinstance(bubble.get("toolFormerData"), dict) else None
        if former and former.get("name"):
            # `rawArgs` is what the model sent, `params` Cursor's tidied form of it: either can name the file.
            raw, params = as_json(former.get("rawArgs")), as_json(former.get("params"))
            args = dict(raw if isinstance(raw, dict) else {}, **(params if isinstance(params, dict) else {}))
            session.call(str(former["name"]), args)
    if not main:
        session.tool_calls = before  # a subagent's edits count for the session, its calls are its own


def cursor_editor_export(db: Path, composer_id: str, cwd: str, parent):
    """One conversation out of the editor's database: {composerData, bubbles}, as Flow reads it."""
    with open_db(db, copy_limit=0) as con:
        row = con.execute("select value from cursorDiskKV where key = ?", ("composerData:" + composer_id,)).fetchone()
        composer = as_json(row[0]) if row else None
        if not isinstance(composer, dict):
            return None
        document = {"composerData": composer, "bubbles": cursor_bubbles(con, composer), "cwd": cwd}
    if parent:
        document["parentId"] = parent
    return document


def slim_cursor(document):
    if not isinstance(document, dict) or not isinstance(document.get("composerData"), dict):
        return document
    composer = {k: document["composerData"][k] for k in CURSOR_COMPOSER_KEYS if k in document["composerData"]}
    bubbles = []
    for bubble in document.get("bubbles") or []:
        kept = {k: bubble[k] for k in CURSOR_BUBBLE_KEYS if k in bubble}
        if isinstance(kept.get("thinking"), dict):
            kept["thinking"] = {"text": kept["thinking"].get("text")}
        former = bubble.get("toolFormerData")
        if isinstance(former, dict):
            kept["toolFormerData"] = {k: former[k] for k in CURSOR_TOOL_KEYS if k in former}
            extra = former.get("additionalData")
            if isinstance(extra, dict) and extra.get("status"):
                kept["toolFormerData"]["additionalData"] = {"status": extra["status"]}
        bubbles.append(kept)
    return dict({k: v for k, v in document.items() if k not in ("composerData", "bubbles", "contentRows")},
                composerData=composer, bubbles=bubbles)


# ---- the CLI's store --------------------------------------------------------

def cursor_store_meta(con) -> dict:
    """A CLI store's own record of itself: JSON, written as hex."""
    row = con.execute("select value from meta where key = '0'").fetchone()
    if not row:
        return {}
    try:
        meta = json.loads(bytes.fromhex(row[0]).decode("utf-8")) if isinstance(row[0], str) else as_json(row[0])
    except ValueError:
        meta = as_json(row[0])
    return meta if isinstance(meta, dict) else {}


def cursor_store_order(root: bytes) -> list:
    """The ids of a conversation's messages, in order, out of the store's index record.

    The record is protobuf. Field 1, repeated, holds one 32-byte id per message; that is all
    that is read of it.
    """
    ids, i = [], 0
    while i < len(root):
        tag, shift = 0, 0
        while i < len(root):  # the field's number and kind, as a varint
            byte = root[i]
            i += 1
            tag |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        kind = tag & 7
        if kind == 0:
            while i < len(root) and root[i] & 0x80:
                i += 1
            i += 1
        elif kind == 1:
            i += 8
        elif kind == 5:
            i += 4
        elif kind == 2:
            size, shift = 0, 0
            while i < len(root):
                byte = root[i]
                i += 1
                size |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
            if tag >> 3 == 1 and size == 32:
                ids.append(root[i:i + size].hex())
            i += size
        else:
            break  # not a record this reader understands: stop rather than guess
    return ids


def cursor_store_messages(con, meta: dict) -> list:
    blobs = {}
    for blob_id, data in con.execute("select id, data from blobs"):
        blobs[blob_id] = bytes(data) if isinstance(data, (bytes, bytearray)) else str(data or "").encode("utf-8")
    order = cursor_store_order(blobs.get(str(meta.get("latestRootBlobId") or ""), b""))
    chosen = [blobs[i] for i in order if i in blobs] or list(blobs.values())  # no index: the order they were stored in
    messages = []
    for data in chosen:
        message = as_json(data) if data[:1] == b"{" else None
        if isinstance(message, dict) and message.get("role"):
            messages.append(message)
    return messages


def cursor_cli_export(store: Path, cwd: str):
    """One conversation out of the CLI's store: {meta, messages}, as Flow reads it."""
    with open_db(store) as con:
        meta = cursor_store_meta(con)
        messages = cursor_store_messages(con, meta)
    meta = {k: meta[k] for k in ("agentId", "name", "mode", "createdAt", "lastUsedModel") if k in meta}
    return {"meta": meta, "cwd": cwd, "messages": messages} if meta.get("agentId") else None


def cursor_cli_sessions(roots: list, spellings: list) -> dict:
    found = {}
    home = cursor_home()
    try:
        hashes = {hashlib.md5(p.encode("utf-8")).hexdigest() for p in spellings}
    except ValueError:  # a system that forbids MD5: such stores are then known by their meta.json alone
        hashes = set()
    stores = sorted(home.glob("chats/*/*/store.db")) + sorted(home.glob("acp-sessions/*/store.db"))
    for store in stores:
        where = json_file(store.parent / "meta.json")
        cwd = str(where.get("cwd") or "") if isinstance(where, dict) else ""
        if cwd:
            if not inside(cwd, roots):
                continue
        elif store.parent.parent.name not in hashes:
            continue  # older stores say where they ran only as a hash of the path
        try:
            with open_db(store) as con:
                meta = cursor_store_meta(con)
                if str(meta.get("agentId") or "") != store.parent.name:
                    continue
                messages = cursor_store_messages(con, meta)
        except (sqlite3.Error, OSError):
            SKIPPED["Cursor CLI sessions that could not be opened"] += 1
            continue
        session = scanned(lambda: cursor_cli_session(store, cwd or roots[0], meta, messages), CURSOR)
        if session is not None and (session.prompts or session.tool_calls):
            found[session.id] = session
    return found


def cursor_cli_session(store: Path, cwd: str, meta: dict, messages: list) -> CursorSession:
    """One conversation in a CLI store, read far enough to list it."""
    session = CursorSession(store, store.parent.name, "cli")
    session.cwd = cwd
    session.title = str(meta.get("name") or "")
    if meta.get("lastUsedModel"):
        session.models[str(meta["lastUsedModel"])] += 1
    for message in messages:
        session.size += len(json.dumps(message, ensure_ascii=False))
        blocks = cursor_blocks(message.get("content"))
        if message.get("role") == "user":
            session.said("\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text"))
        elif message.get("role") == "assistant":
            for block in blocks:
                if block.get("type") == "tool-call":
                    args = block.get("args") if isinstance(block.get("args"), dict) else as_json(block.get("args"))
                    session.call(str(block.get("toolName") or ""), args)
    began = [t for t in (session.started, stamp(meta.get("createdAt"))) if t]
    session.started = min(began) if began else ""
    session.ended = max(session.ended, file_time(store))
    return session


# ---- agent transcripts ------------------------------------------------------

def cursor_slugs(path: str) -> set:
    """How Cursor names a project's folder: the path with everything but letters and digits made a
    dash. Whether runs of dashes are kept is not settled, so both are tried."""
    plain = re.sub(r"[^A-Za-z0-9]", "-", path.lstrip("/"))
    return {plain, re.sub(r"-+", "-", plain).strip("-")}


def cursor_summaries() -> dict:
    """Conversation id -> (title, model), from the side database Cursor keeps them in."""
    db = cursor_home() / "ai-tracking" / "ai-code-tracking.db"
    if not db.is_file():
        return {}
    try:
        with open_db(db) as con:
            rows = con.execute("select conversationId, title, model from conversation_summaries").fetchall()
    except (sqlite3.Error, OSError):
        return {}
    return {str(r[0]): (str(r[1] or ""), str(r[2] or "")) for r in rows}


def cursor_transcript_sessions(roots: list, spellings: list, skip: set) -> dict:
    found = {}
    projects = cursor_home() / "projects"
    if not projects.is_dir():
        return found
    names = {slug: path for path in spellings for slug in cursor_slugs(path)}
    summaries = None
    for name, cwd in sorted(names.items()):
        folder = projects / name / "agent-transcripts"
        if not folder.is_dir():
            continue
        flat = {p.stem: p for p in folder.glob("*.jsonl")}
        nested = {p.parent.name: p for p in folder.glob("*/*.jsonl") if p.stem == p.parent.name}
        for sid, path in sorted({**flat, **nested}.items()):
            if sid in skip or sid in found:
                continue
            session = scanned(lambda: cursor_transcript_session(path, sid, cwd), CURSOR)
            if session is None or not (session.prompts or session.tool_calls):
                continue
            if summaries is None:
                summaries = cursor_summaries()
            session.title, session.model_hint = summaries.get(sid, ("", ""))
            if session.model_hint:
                session.models[session.model_hint] += 1
            found[sid] = session
    return found


def cursor_transcript_session(path: Path, sid: str, cwd: str) -> CursorSession:
    """One agent transcript, with the transcripts of the subagents it started."""
    session = CursorSession(path, sid, "transcript")
    session.cwd = cwd
    for record in records_of(path, everything=True):
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        blocks = cursor_blocks(message.get("content"))
        if record.get("role") == "user":
            session.said("\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text"))
        elif record.get("role") == "assistant":
            for block in blocks:
                if block.get("type") == "tool_use":
                    session.call(str(block.get("name") or ""), block.get("input"))
    subs = path.parent / "subagents"
    if path.parent.name == sid and subs.is_dir():
        session.children = sorted(subs.glob("*.jsonl"))
        calls = session.tool_calls
        for child in session.children:
            for record in records_of(child, everything=True):
                message = record.get("message") if isinstance(record.get("message"), dict) else {}
                for block in cursor_blocks(message.get("content")):
                    if record.get("role") == "assistant" and block.get("type") == "tool_use":
                        session.call(str(block.get("name") or ""), block.get("input"))
        session.tool_calls = calls  # a subagent's edits count for the session, its calls are its own
    # A transcript has no times but the ones in its prompts. It was last written when it ended.
    session.ended = max(session.ended, file_time(path))
    session.started = session.started or session.ended
    session.size = sum(p.stat().st_size for p in session.files() if p.exists())
    return session


def cursor_sessions(repo: Repo, roots: list) -> list:
    """The Cursor conversations about this repository, each from the store that says the most."""
    # Cursor hashes and encodes the path as it saw it, which may be through a symlink.
    spellings = list(dict.fromkeys(roots + list(repo.worktrees())))
    found = cursor_editor_sessions(roots)
    for sid, session in cursor_cli_sessions(roots, spellings).items():
        found.setdefault(sid, session)
    for sid, session in cursor_transcript_sessions(roots, spellings, set(found)).items():
        found.setdefault(sid, session)
    return list(found.values())

# ── GitHub Copilot ───────────────────────────────────────────────────────────
#
# Two products write sessions. The Copilot CLI keeps an event log per session under
# ~/.copilot/session-state. Copilot Chat in VS Code keeps one file per chat under the editor's
# workspaceStorage: a JSON object, or since VS Code 1.109 a log of changes to that object.

COPILOT_EDITS = frozenset({"edit", "create", "str_replace_editor", "apply_patch"})
COPILOT_WRAPPERS = re.compile(
    r"<(reminder|attachments|context|current_datetime|reminderInstructions)>.*?</\1>|<pr_metadata[^>]*/>"
    r"|</?(userRequest|user_query)>", re.S)
# Events of a CLI log that Flow does not read: the system prompt, hooks, permissions, usage totals.
COPILOT_DROP_EVENTS = ("system.message", "hook.", "permission.", "external_tool.", "session.truncation",
                       "session.shutdown", "session.usage", "skill.invoked", "human_response.")
VSCODE_EDITS = {"replace_string_in_file": "filePath", "insert_edit_into_file": "filePath", "create_file": "filePath",
                "edit_notebook_file": "filePath", "copilot_replaceString": "filePath", "copilot_insertEdit": "filePath",
                "copilot_createFile": "filePath"}
VSCODE_PRODUCTS = ("Code", "Code - Insiders", "VSCodium", "Code - OSS")
# Of a VS Code chat session, what stays here: the unsent draft, who was signed in, the context the
# editor wrapped around each prompt, suggestions and citations.
VSCODE_DROP_SESSION = ("inputState", "requesterUsername", "requesterAvatarIconUri", "responderAvatarIconUri",
                       "pendingRequests", "repoData", "sessionCostInfo")
VSCODE_DROP_REQUEST = ("variableData", "followups", "contentReferences", "codeCitations", "usedContext", "agent")
VSCODE_DROP_METADATA = ("renderedUserMessage", "renderedGlobalContext", "codeBlocks", "summary", "summaries")


def copilot_homes() -> list:
    """The CLI's home, and the place builds before the move to ~/.copilot kept their state."""
    homes = [os.environ.get("COPILOT_HOME") or os.path.join(str(Path.home()), ".copilot")]
    if os.environ.get("XDG_STATE_HOME"):
        homes.append(os.path.join(os.environ["XDG_STATE_HOME"], ".copilot"))
    return [Path(h) for h in dict.fromkeys(os.path.realpath(h) for h in homes) if os.path.isdir(h)]


def yaml_values(path: Path) -> dict:
    """The top-level `key: value` pairs of a small YAML file such as a session's workspace.yaml."""
    values = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*?)\s*$", line)
        if m and m.group(2):
            value = m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[m.group(1)] = value
    return values


def copilot_prompt(data: dict) -> str:
    """The text of a user.message, or "" when the CLI rather than a person wrote it."""
    source = str(data.get("source") or "").lower()
    if (source and source != "user") or data.get("isAutopilotContinuation") or data.get("agentAuthored"):
        return ""
    content = data.get("content")
    return COPILOT_WRAPPERS.sub("", content).strip() if isinstance(content, str) else ""


class CopilotSession(Session):
    """One Copilot CLI session: its event log."""

    harness = COPILOT

    def scan(self) -> "CopilotSession":
        folder = self.path.parent if self.path.name == "events.jsonl" else None
        self.id = folder.name if folder else self.path.stem
        for record in records_of(self.path, everything=True):
            kind, data = record.get("type"), record.get("data")
            if not isinstance(kind, str) or not isinstance(data, dict) or record.get("checkpoint"):
                continue
            ts = stamp(record.get("timestamp"))
            if ts:
                self.started = min(self.started or ts, ts)
                self.ended = max(self.ended, ts)
            child = bool(record.get("agentId") or data.get("parentToolCallId"))
            if kind in ("session.start", "session.resume", "session.context_changed"):
                self.id = str(data.get("sessionId") or self.id)
                context = data.get("context") if isinstance(data.get("context"), dict) else data
                self.cwd = str(context.get("cwd") or self.cwd)
                if context.get("branch"):
                    self.branches.add(str(context["branch"]))
                if data.get("selectedModel"):
                    self.models[data["selectedModel"]] += 1
            elif kind == "session.model_change" and data.get("newModel"):
                self.models[data["newModel"]] += 1
            elif kind == "user.message" and not child:
                text = copilot_prompt(data)
                if text:
                    self.prompts += 1
                    self.first_prompt = self.first_prompt or text
            elif kind == "assistant.message":
                for request in data.get("toolRequests") or []:
                    if not isinstance(request, dict):
                        continue
                    self.tool_calls += 0 if child else 1
                    args = request.get("arguments")
                    args = as_json(args) if isinstance(args, str) and args.lstrip().startswith("{") else args
                    name = str(request.get("name") or "")
                    if name not in COPILOT_EDITS:
                        continue
                    if isinstance(args, dict) and isinstance(args.get("path"), str) and args.get("command") != "view":
                        self.edited.add(resolve_path(args["path"], self.cwd))
                    patch = args if isinstance(args, str) else (args.get("input") or args.get("patch")) if isinstance(args, dict) else ""
                    if isinstance(patch, str) and "*** Begin Patch" in patch:
                        self.edited |= patch_paths(patch, self.cwd)
            elif kind == "session.shutdown":
                changes = data.get("codeChanges") if isinstance(data.get("codeChanges"), dict) else {}
                self.edited.update(resolve_path(p, self.cwd) for p in changes.get("filesModified") or [] if isinstance(p, str))
        if folder:
            about = yaml_values(folder / "workspace.yaml")
            self.title = about.get("name") or about.get("summary") or ""
            self.cwd = self.cwd or about.get("cwd") or about.get("git_root") or ""
            if about.get("branch"):
                self.branches.add(about["branch"])
        try:
            self.size = self.path.stat().st_size
        except OSError:
            self.size = 0
        return self

    def uploads(self) -> list:
        # The log does not hold its own title, and every session's log has the same file name.
        head = {"type": "flow_session", "harness": COPILOT, "session_id": self.id, "cwd": self.cwd, "title": self.title,
                "branch": sorted(self.branches)[0] if len(self.branches) == 1 else ""}
        return [Upload("copilot-%s.jsonl" % self.id, harness=COPILOT,
                       build=lambda: [head] + list(records_of(self.path, everything=True)))]


def copilot_cli_sessions(roots: list) -> dict:
    found = {}
    for home in copilot_homes():
        state = home / "session-state"
        if not state.is_dir():
            continue
        logs = sorted(state.glob("*/events.jsonl")) + sorted(p for p in state.glob("*.jsonl") if p.is_file())
        for path in logs:
            start = first_record(path)
            data = start.get("data") if isinstance(start.get("data"), dict) else {}
            context = data.get("context") if isinstance(data.get("context"), dict) else {}
            cwd = context.get("cwd") or (yaml_values(path.parent / "workspace.yaml").get("cwd") if path.name == "events.jsonl" else "")
            # A session can change folder as it goes, so the quick look only rules out the certain misses.
            if cwd and not inside(str(cwd), roots) and not inside(str(context.get("gitRoot") or ""), roots):
                continue
            session = scanned(CopilotSession(path).scan, COPILOT)
            if (session is None or session.id in found or not inside(session.cwd, roots)
                    or not (session.prompts or session.tool_calls)):
                continue
            found[session.id] = session
    return found


# ---- Copilot Chat in VS Code ------------------------------------------------

def vscode_user_dirs() -> list:
    home = str(Path.home())
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    dirs = []
    for product in VSCODE_PRODUCTS:
        dirs += [os.path.join(home, "Library", "Application Support", product, "User"),
                 os.path.join(config, product, "User")]
    return [Path(d) for d in dirs if os.path.isdir(d)]


def uri_path(uri) -> str:
    """The local path of a file:// URI, or "" for anything else (a remote, a container)."""
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return ""
    parts = urllib.parse.urlsplit(uri)
    return urllib.parse.unquote(parts.path) if parts.netloc in ("", "localhost") else ""


def vscode_workspace_folder(folder: Path, roots: list) -> str:
    """The folder a workspaceStorage entry is for, if it is one of this repository's checkouts."""
    about = json_file(folder / "workspace.json")
    if not isinstance(about, dict):
        return ""
    path = uri_path(about.get("folder"))
    if path:
        return path if inside(path, roots) else ""
    workspace = uri_path(about.get("workspace"))  # a .code-workspace file naming several folders
    listed = json_file(Path(workspace)) if workspace else None
    for entry in (listed.get("folders") or []) if isinstance(listed, dict) else []:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            candidate = resolve_path(entry["path"], os.path.dirname(workspace))
            if inside(candidate, roots):
                return candidate
    return ""


def replay_log(records) -> dict | None:
    """The session a VS Code chat log describes: its first object with every later change applied.

    An entry is {kind, k, v, i}: 0 replaces everything, 1 sets the value at path k (or removes it
    when there is no v), 2 appends v to the array at k after cutting it to i items, 3 removes.
    """
    state = None
    for entry in records:
        kind, path = entry.get("kind"), entry.get("k")
        if kind == 0:
            state = entry.get("v")
            continue
        if state is None or not isinstance(path, list) or not path:
            continue
        try:
            cur = state
            for segment in path[:-1]:
                cur = cur[segment]
            last = path[-1]
            # An object is keyed by name and an array by position: anything else is damage.
            if not (isinstance(cur, dict) and isinstance(last, str)) and not (
                    isinstance(cur, list) and isinstance(last, int) and not isinstance(last, bool)):
                continue
            if kind in (1, 3):
                if kind == 1 and "v" in entry:
                    if isinstance(cur, list) and last == len(cur):
                        cur.append(entry["v"])
                    else:
                        cur[last] = entry["v"]
                elif isinstance(cur, dict):
                    cur.pop(last, None)
            elif kind == 2:
                items = cur.get(last) if isinstance(cur, dict) else cur[last]
                items = items if isinstance(items, list) else []
                if isinstance(entry.get("i"), int):
                    del items[entry["i"]:]
                items.extend(entry.get("v") or [])
                cur[last] = items
        except (KeyError, IndexError, TypeError):
            continue  # a change to something that is not there: the log is damaged at this line
    return state if isinstance(state, dict) else None


def vscode_chat(path: Path):
    """A chat session file as the object it stores, whichever of the two forms the file is in."""
    if path.suffix == ".jsonl":
        return replay_log(records_of(path, everything=True))
    document = json_file(path)
    return document if isinstance(document, dict) and isinstance(document.get("requests"), list) else None


def vscode_not_typed(request: dict) -> bool:
    origin = request.get("origin") if isinstance(request.get("origin"), dict) else {}
    return bool(request.get("isSystemInitiated") or request.get("hiddenFromTranscript")
                or request.get("requestHiddenFromTranscript") or request.get("confirmation")
                or request.get("requestSource") in ("agentMerge", "artifactIntegration")
                or origin.get("kind") == "delegation" or request.get("terminalExecutionId"))


class VSCodeSession(Session):
    """One Copilot Chat session in VS Code."""

    harness = COPILOT

    def __init__(self, path: Path, cwd: str) -> None:
        super().__init__(path)
        self.cwd = cwd

    def scan(self) -> "VSCodeSession":
        document = vscode_chat(self.path)
        if not document:
            return self
        self.id = str(document.get("sessionId") or self.path.stem)
        self.title = str(document.get("customTitle") or document.get("computedTitle") or "")
        times = [document.get("creationDate")]
        for request in document.get("requests") or []:
            if not isinstance(request, dict):
                continue
            state = request.get("modelState") if isinstance(request.get("modelState"), dict) else {}
            times += [request.get("timestamp"), state.get("completedAt")]
            message = request.get("message")
            text = message if isinstance(message, str) else (message or {}).get("text") if isinstance(message, dict) else ""
            if isinstance(text, str) and text.strip() and not vscode_not_typed(request):
                self.prompts += 1
                self.first_prompt = self.first_prompt or text.strip()
            model = str(request.get("modelId") or "").split("/", 1)[-1]
            if model:
                self.models[model] += 1
            result = request.get("result") if isinstance(request.get("result"), dict) else {}
            meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
            parts = [p for p in request.get("response") or [] if isinstance(p, dict)] if isinstance(request.get("response"), list) else []
            calls = [c for r in meta.get("toolCallRounds") or [] if isinstance(r, dict)
                     for c in r.get("toolCalls") or [] if isinstance(c, dict)]
            self.tool_calls += len(calls) or len([p for p in parts if p.get("kind") == "toolInvocationSerialized"])
            for call in calls:
                args = as_json(call.get("arguments")) if isinstance(call.get("arguments"), str) else call.get("arguments")
                args = args if isinstance(args, dict) else {}
                name = str(call.get("name") or "")
                if name in VSCODE_EDITS and isinstance(args.get("filePath"), str):
                    self.edited.add(resolve_path(args["filePath"], self.cwd))
                elif name == "multi_replace_string_in_file":
                    self.edited.update(resolve_path(e["filePath"], self.cwd) for e in args.get("replacements") or []
                                       if isinstance(e, dict) and isinstance(e.get("filePath"), str))
                elif name == "apply_patch":
                    self.edited |= patch_paths(str(args.get("input") or ""), self.cwd)
            # What the editor itself applied, whichever tool asked for it.
            for part in parts:
                uri = part.get("uri") if part.get("kind") == "textEditGroup" and isinstance(part.get("uri"), dict) else {}
                if uri.get("scheme", "file") == "file" and (uri.get("fsPath") or uri.get("path")):
                    self.edited.add(str(uri.get("fsPath") or uri.get("path")))
        stamps = sorted(t for t in (stamp(x) for x in times) if t)
        # The session's own times. The file is rewritten for other reasons too (a rename, a draft).
        self.started = stamps[0] if stamps else file_time(self.path)
        self.ended = stamps[-1] if stamps else file_time(self.path)
        try:
            self.size = self.path.stat().st_size
        except OSError:
            self.size = 0
        return self

    def uploads(self) -> list:
        def build():
            document = vscode_chat(self.path)
            return dict(document, flow={"cwd": self.cwd}) if document else None
        return [Upload("vscode-chat-%s.json" % self.id, harness=COPILOT, build=build)]


def vscode_sessions(roots: list) -> dict:
    found = {}
    for user_dir in vscode_user_dirs():
        storage = user_dir / "workspaceStorage"
        if not storage.is_dir():
            continue
        for folder in sorted(storage.iterdir()):
            chats = folder / "chatSessions"
            if not chats.is_dir():
                continue
            cwd = vscode_workspace_folder(folder, roots)
            if not cwd:
                continue
            # Both forms can be there for one session. The log is the one VS Code itself reads first.
            files = {p.stem: p for p in sorted(chats.glob("*.json"))}
            files.update({p.stem: p for p in sorted(chats.glob("*.jsonl"))})
            for path in files.values():
                session = scanned(VSCodeSession(path, cwd).scan, COPILOT)
                if session is not None and session.id not in found and (session.prompts or session.tool_calls):
                    found[session.id] = session
    return found


def copilot_sessions(repo: Repo, roots: list) -> list:
    """The Copilot sessions about this repository: the CLI's, and Copilot Chat's in VS Code."""
    found = copilot_cli_sessions(roots)
    for sid, session in vscode_sessions(roots).items():
        found.setdefault(sid, session)
    return list(found.values())


def slim_copilot_event(record: dict):
    kind = record.get("type")
    if not isinstance(kind, str) or kind == "flow_session":
        return record
    if record.get("checkpoint") or kind.startswith(COPILOT_DROP_EVENTS):
        return None
    data = record.get("data")
    if isinstance(data, dict):
        drop = {"user.message": ("transformedContent",), "assistant.message": ("reasoningOpaque", "encryptedContent"),
                "tool.execution_complete": ("toolTelemetry",)}.get(kind, ())
        record = dict(record, data={k: v for k, v in data.items() if k not in drop})
    return record


def slim_vscode_chat(document):
    if not isinstance(document, dict) or not isinstance(document.get("requests"), list):
        return document
    requests = []
    for request in document["requests"]:
        if not isinstance(request, dict):
            continue
        request = {k: v for k, v in request.items() if k not in VSCODE_DROP_REQUEST}
        result = request.get("result")
        if isinstance(result, dict) and isinstance(result.get("metadata"), dict):
            meta = {k: v for k, v in result["metadata"].items() if k not in VSCODE_DROP_METADATA}
            request["result"] = dict(result, metadata=meta)
        requests.append(request)
    return dict({k: v for k, v in document.items() if k not in VSCODE_DROP_SESSION}, requests=requests)

# ── every harness ────────────────────────────────────────────────────────────

FINDERS = {CLAUDE_CODE: claude_sessions, CODEX: codex_sessions, OPENCODE: opencode_sessions,
           CURSOR: cursor_sessions, COPILOT: copilot_sessions}


def slim_record(harness: str, record: dict):
    """One record of a session file without what Flow does not read, or None to leave it out."""
    if not isinstance(record, dict) or record.get("type") == "flow_session":
        return record
    if harness == CODEX:
        return slim_codex(record)
    if harness == COPILOT:
        return slim_copilot_event(record)
    return record


def slim_document(harness: str, document):
    """A session sent as one JSON document, without what Flow does not read."""
    if harness == OPENCODE:
        return slim_opencode(document)
    if harness == CURSOR:
        return slim_cursor(document)
    if harness == COPILOT:
        return slim_vscode_chat(document)
    return document


def session_row(s: Session, width: int) -> tuple:
    right = " %s %s %s" % (when(s.ended), glyph("·", "-"), span(s.started, s.ended))
    head = pad(clip(s.label, max(width - width_of(right), 16)), max(width - width_of(right), 16)) + c(right, "dim")
    bits = [c(s.harness, "blue")]
    if s.reason:
        bits.append(c(glyph("◆ ", "* ") + s.reason, "mint"))
    bits.append(c(plural(s.prompts, "prompt"), "dim"))
    if s.model:
        bits.append(c(s.model.replace("claude-", ""), "violet"))
    if s.subagents:
        bits.append(c(plural(s.subagents, "subagent"), "dim"))
    branches = sorted(b for b in s.branches if b != "HEAD")
    if branches:
        bits.append(c(glyph("⎇ ", "") + clip(", ".join(branches), 28), "sky"))
    bits.append(c(human_size(s.size), "dim"))
    return head, c(glyph(" · ", " - "), "faint").join(bits)


def prepare_upload(path: Path, slim: bool, blank: bool, harness: str = CLAUDE_CODE) -> tuple:
    """A transcript file as it will be sent: (bytes, credentials replaced).

    `slim` leaves out what Flow does not read. `blank` replaces credentials.
    """
    if not slim and not blank:
        # Sent as it is on disk, except that a rollout Codex compressed is unpacked: Flow reads text.
        return (unzstd(path) or b"") if path.suffix == ".zst" else path.read_bytes(), 0
    if harness != CLAUDE_CODE:
        return prepare_other(path, slim, blank, harness)
    if path.name.endswith(".json"):
        try:
            meta, redactions = scrub(json.loads(path.read_text(encoding="utf-8", errors="replace"))) if blank else (None, 0)
        except ValueError:
            return b"", 0
        return (json.dumps(meta, ensure_ascii=False).encode("utf-8") if blank else path.read_bytes()), redactions
    lines, redactions = [], 0
    for record in records_of(path, everything=not slim):
        if slim:
            if record.get("type") in SKIP_TYPES:
                continue
            # The tool result is in the message already. From the record beside it Flow needs the
            # link to a subagent and the evidence of what an edit changed.
            kept = slim_tool_result(record.pop("toolUseResult", None))
            if kept:
                record["toolUseResult"] = kept
            content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        block.pop("signature", None)
        if blank:
            record, n = scrub(record)
            redactions += n
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b"", redactions


def prepare_other(path: Path, slim: bool, blank: bool, harness: str) -> tuple:
    """prepare_upload for a harness other than Claude Code: its own records, trimmed and blanked."""
    if path.suffix == ".json":
        try:
            document = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return b"", 0
        if slim:
            document = slim_document(harness, document)
        document, redactions = scrub(document) if blank else (document, 0)
        return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), redactions
    lines, redactions = [], 0
    for record in records_of(path, everything=True):
        if slim:
            record = slim_record(harness, record)
            if record is None:
                continue
        if blank:
            record, n = scrub(record)
            redactions += n
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + "\n").encode("utf-8") if lines else b"", redactions


# ═════════════════════════════════════════════════════════ hook collector ══
#
# Opt-in. `mom flow hooks install` registers `mom flow hook` as a Claude Code hook for one
# project. While a session runs it writes down, for every tool call that changes files, each
# changed file as it was before and after, and at the start which commit the session began on.
# Flow's Diff Trace replays edits exactly from that, including the ones made by shell commands,
# which a transcript alone cannot show. Nothing is sent anywhere: the log stays in the project
# (.flow/hooks/<session>.jsonl) until `mom flow pr` uploads it with the session.
#
# The hook is a passive observer. It prints nothing, always exits 0, and never blocks a tool.

HOOK_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
HOOK_OTHER_EVENTS = ("SessionStart", "PreCompact", "SubagentStop", "Stop", "SessionEnd")
HOOK_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
HOOK_CONTENT_LIMIT = 256 * 1024
HOOK_FILE_LIMIT = 200
HOOK_MARK = "flow hook"
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{6,120}$")


def hook_dir(project) -> Path:
    return Path(project) / ".flow" / "hooks"


def hook_log_of(session) -> Path | None:
    """The hook collector's log for a session, when one was kept in a checkout it ran in."""
    if not SAFE_ID.match(session.id or ""):
        return None
    seen = set()
    for start in (session.cwd, os.getcwd()):
        folder = Path(start) if start else None
        while folder is not None and str(folder) not in seen:
            seen.add(str(folder))
            log = hook_dir(folder) / ("%s.jsonl" % session.id)
            if log.is_file():
                return log
            folder = folder.parent if folder.parent != folder else None
    return None


def file_state(path) -> dict:
    """A file as it is now: whether it exists, a digest, and its text when it is text of a sane size."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return {"exists": False}
    state = {"exists": True, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if len(data) <= HOOK_CONTENT_LIMIT and b"\x00" not in data[:8192]:
        try:
            state["content"] = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return state


def hook_git(cwd: str, *args: str) -> bytes | None:
    try:
        done = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def dirty_paths(root: str) -> list:
    """Paths git says differ from HEAD, untracked ones included, relative to the checkout."""
    out = hook_git(root, "status", "--porcelain", "-z", "--untracked-files=all")
    if out is None:
        return []
    paths, parts, i = [], out.decode("utf-8", "replace").split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC" and i < len(parts):  # a rename or copy: the name it had follows
            paths.append(parts[i])
            i += 1
    return [p for p in dict.fromkeys(paths) if not p.startswith(".flow/")][:HOOK_FILE_LIMIT]


def head_state(root: str, rel: str) -> dict:
    """A file as the last commit has it."""
    data = hook_git(root, "show", "HEAD:%s" % rel)
    if data is None:
        return {"exists": False}
    state = {"exists": True, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if len(data) <= HOOK_CONTENT_LIMIT and b"\x00" not in data[:8192]:
        try:
            state["content"] = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return state


def hook_record(data: dict, project: str | None = None) -> dict | None:
    """Handles one hook invocation. Returns the record written to the log, if one was."""
    event, sid = data.get("hook_event_name"), data.get("session_id")
    if not isinstance(sid, str) or not SAFE_ID.match(sid) or event not in HOOK_TOOL_EVENTS + HOOK_OTHER_EVENTS:
        return None
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    folder = hook_dir(project or os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    record = {"type": "flow-hook", "v": 1, "session_id": sid, "event": event, "cwd": cwd,
              "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
    if isinstance(data.get("agent_id"), str):
        record["agent_id"] = data["agent_id"]
    tool, call_id = data.get("tool_name"), data.get("tool_use_id")
    if event in HOOK_TOOL_EVENTS:
        if tool not in HOOK_TOOLS or not isinstance(call_id, str) or not SAFE_ID.match(call_id):
            return None
        pending = folder / ".pending" / ("%s.json" % call_id)
        tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        if event == "PreToolUse":
            if tool == "Bash":
                root = (hook_git(cwd, "rev-parse", "--show-toplevel") or b"").decode("utf-8", "replace").strip()
                if not root:
                    return None
                stash = {"kind": "tree", "root": root,
                         "dirty": {rel: file_state(os.path.join(root, rel)) for rel in dirty_paths(root)}}
            else:
                path = tool_input.get("file_path") or tool_input.get("notebook_path")
                if not isinstance(path, str) or not path:
                    return None
                stash = {"kind": "file", "path": os.path.join(cwd, path), "state": file_state(os.path.join(cwd, path))}
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text(json.dumps(stash), encoding="utf-8")
            return None
        try:
            stash = json.loads(pending.read_text(encoding="utf-8"))
            pending.unlink()
        except (OSError, ValueError):
            return None  # nothing was noted before the call, so there is nothing to compare with
        changed = []
        differs = lambda a, b: a.get("exists") != b.get("exists") or a.get("sha256") != b.get("sha256")  # noqa: E731
        if stash.get("kind") == "file":
            after = file_state(stash["path"])
            if differs(stash["state"], after):
                changed.append({"path": stash["path"], "before": stash["state"], "after": after})
        else:
            root, before_all = stash["root"], stash.get("dirty") or {}
            for rel in dict.fromkeys(list(before_all) + dirty_paths(root)):
                after = file_state(os.path.join(root, rel))
                before = before_all[rel] if rel in before_all else head_state(root, rel)
                if differs(before, after):
                    changed.append({"path": os.path.join(root, rel), "before": before, "after": after})
        if not changed:
            return None  # the call changed no file: nothing worth a line in the log
        record.update({"tool_use_id": call_id, "tool_name": tool, "files": changed[:HOOK_FILE_LIMIT]})
        if isinstance(data.get("duration_ms"), (int, float)):
            record["duration_ms"] = int(data["duration_ms"])
        if event == "PostToolUseFailure":
            record["failed"] = True
    elif event == "SessionStart":
        root = (hook_git(cwd, "rev-parse", "--show-toplevel") or b"").decode("utf-8", "replace").strip()
        record["source"] = data.get("source")
        if root:
            record["git"] = {"root": root,
                             "head": (hook_git(root, "rev-parse", "HEAD") or b"").decode().strip() or None,
                             "branch": (hook_git(root, "symbolic-ref", "--quiet", "--short", "HEAD") or b"").decode().strip() or None,
                             "dirty": dirty_paths(root)}
    elif event == "PreCompact":
        record["trigger"] = data.get("trigger")
    elif event == "SessionEnd":
        record["reason"] = data.get("reason")
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ("%s.jsonl" % sid), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    return record


def hook_main() -> int:
    """`mom flow hook`: what Claude Code runs. Silent, and it always succeeds."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if isinstance(data, dict):
            hook_record(data)
    except Exception:  # an observer must never get in the way of what it observes
        pass
    return 0


def hook_command() -> str:
    path = shutil.which("mom") or os.path.abspath(sys.argv[0])
    return '"%s" flow hook' % path if " " in path else "%s flow hook" % path


def hook_settings(command: str) -> dict:
    """The `hooks` settings that register the collector."""
    entry = {"type": "command", "command": command, "timeout": 10}
    hooks = {event: [{"matcher": "|".join(HOOK_TOOLS), "hooks": [dict(entry)]}] for event in HOOK_TOOL_EVENTS}
    hooks.update({event: [{"hooks": [dict(entry)]}] for event in HOOK_OTHER_EVENTS})
    return hooks


def is_ours(group) -> bool:
    return isinstance(group, dict) and any(isinstance(h, dict) and HOOK_MARK in str(h.get("command", ""))
                                           for h in group.get("hooks") or [])


def settings_target(args) -> Path:
    if getattr(args, "user", False):
        return claude_home() / "settings.json"
    if not git_ok("rev-parse", "--is-inside-work-tree"):
        raise Fail("This folder is not inside a git repository.", "Run it in the project you want to record.")
    return Path(git("rev-parse", "--show-toplevel").strip()) / ".claude" / "settings.local.json"


def read_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Fail("%s is not valid JSON, so mom left it alone." % tilde(path)) from None
    if not isinstance(value, dict):
        raise Fail("%s does not hold a settings object, so mom left it alone." % tilde(path))
    return value


def cmd_hooks(args) -> int:
    action = args.action or "status"
    command = hook_command()
    if action == "print":
        sys.stdout.write(json.dumps({"hooks": hook_settings(command)}, indent=2) + "\n")
        return 0
    target = settings_target(args)
    settings = read_settings(target)
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    installed = [e for e in HOOK_TOOL_EVENTS + HOOK_OTHER_EVENTS if any(is_ours(g) for g in hooks.get(e) or [])]
    say()
    if action == "status":
        if installed:
            ok("The hook collector is installed in %s" % c(tilde(target), "sky"))
            detail("It records %s." % ", ".join(installed))
        else:
            note("The hook collector is not installed in %s." % tilde(target))
            detail("Install it for this project: mom flow hooks install")
        logs = sorted(hook_dir(target.parent.parent).glob("*.jsonl")) if not getattr(args, "user", False) else []
        if logs:
            detail("%s recorded in %s" % (plural(len(logs), "session"), tilde(hook_dir(target.parent.parent))))
        say()
        return 0
    if action == "install":
        if getattr(args, "user", False):
            warn("--user installs the collector for every project on this account.")
        say("  This adds hooks to %s." % c(tilde(target), "sky"))
        detail("Claude Code will run `mom flow hook` around edits and shell commands, and at the start")
        detail("and end of a session. It writes what changed to .flow/hooks/ in the project and sends")
        detail("nothing anywhere. `mom flow pr` uploads the log with the session it belongs to.")
        say()
        if not args.yes:
            if not T.interactive:
                raise Fail("Not changing Claude Code's settings without a yes.", "Add --yes, or run mom in a terminal.")
            if not confirm("Install the hook collector?", True):
                note("Nothing was changed.")
                return 0
        for event, groups in hook_settings(command).items():
            kept = [g for g in hooks.get(event) or [] if not is_ours(g)]
            hooks[event] = kept + groups
        settings["hooks"] = hooks
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        if not getattr(args, "user", False):
            exclude = Path(git("rev-parse", "--git-path", "info/exclude").strip())
            try:
                lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
                if ".flow/" not in lines:
                    exclude.parent.mkdir(parents=True, exist_ok=True)
                    exclude.write_text("\n".join(lines + [".flow/"]) + "\n", encoding="utf-8")
            except OSError:
                pass
        ok("Installed. Sessions started in this project from now on are recorded.")
        detail("Remove it again with: mom flow hooks uninstall%s" % (" --user" if getattr(args, "user", False) else ""))
        say()
        return 0
    if action == "uninstall":
        for event in list(hooks):
            hooks[event] = [g for g in hooks[event] or [] if not is_ours(g)]
            if not hooks[event]:
                del hooks[event]
        if hooks:
            settings["hooks"] = hooks
        else:
            settings.pop("hooks", None)
        if installed:
            target.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            ok("Removed the hook collector from %s" % c(tilde(target), "sky"))
            detail("Logs already written stay in .flow/hooks/ until you delete them.")
        else:
            note("The hook collector was not installed in %s." % tilde(target))
        say()
        return 0
    raise Fail("mom flow hooks takes install, uninstall, status or print.")


def cmd_decide(args) -> int:
    """Writes a decision record into the session's hook log: what was decided and on what grounds.
    Meant for an agent told to keep such records; Flow shows them beside the changes they explain."""
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or (git("rev-parse", "--show-toplevel", check=False).strip() or os.getcwd()))
    folder = hook_dir(root)
    session = args.session
    if not session:
        logs = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not logs:
            raise Fail("No recorded session to attach the decision to.", "Name one: mom flow decide --session <id> ...")
        session = logs[-1].stem
    if not SAFE_ID.match(session):
        raise Fail("Not a session id: %r." % session)
    split = lambda value: [x.strip() for x in (value or "").split(",") if x.strip()]  # noqa: E731
    record = {"type": "flow-decision", "v": 1, "session_id": session, "id": args.id or "D%d" % int(time.time()),
              "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
              "title": args.title, "because": args.because or "", "supporting_events": split(args.events),
              "changes": split(args.changes), "assumptions": list(args.assume or []),
              "expected": args.expect or "", "verification": args.verify or ""}
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ("%s.jsonl" % session), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    say("  %s Decision %s recorded for session %s" % (c(glyph("✔", "ok"), "mint", bold=True), record["id"], session[:8]))
    return 0


# ══════════════════════════════════════════════════════════════════ github ══


class GitHub:
    """Signing in with the Flow GitHub App's device flow, and opening the pull request."""

    def __init__(self, config: dict, client_id: str | None, app_slug: str | None) -> None:
        self.config = config
        self.client_id = client_id
        self.app_slug = app_slug
        self.api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
        self.web = os.environ.get("MOM_GITHUB_URL", "https://github.com").rstrip("/")
        self.source = ""

    @property
    def saved(self) -> dict:
        return (self.config.get("flow") or {}).get("github") or {}

    def _store(self, value: dict | None) -> None:
        flow = self.config.setdefault("flow", {})
        if value is None:
            flow.pop("github", None)
        else:
            flow["github"] = value
        save_config(self.config)

    def _post_form(self, path: str, fields: dict) -> dict:
        req = urllib.request.Request(self.web + path, data=urllib.parse.urlencode(fields).encode(),
                                     headers={"Accept": "application/json", "User-Agent": "mom/%s" % __version__})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except ValueError:
                raise Fail("GitHub answered %d while signing in." % e.code) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Fail("Could not reach GitHub (%s)." % getattr(e, "reason", e)) from None

    def token(self) -> str | None:
        """A token to act as the person on GitHub, from wherever one is already available."""
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            if os.environ.get(name):
                self.source = "$" + name
                return os.environ[name]
        saved = self.saved
        if saved.get("access_token") and saved.get("client_id") == self.client_id:
            if not saved.get("expires_at") or saved["expires_at"] - 120 > time.time():
                self.source = "the Flow GitHub App"
                return saved["access_token"]
            if saved.get("refresh_token"):
                fresh = self._post_form("/login/oauth/access_token", {
                    "client_id": self.client_id, "grant_type": "refresh_token", "refresh_token": saved["refresh_token"]})
                if fresh.get("access_token"):
                    self._remember(fresh, saved.get("login"))
                    self.source = "the Flow GitHub App"
                    return fresh["access_token"]
            self._store(None)
        if shutil.which("gh"):
            done = subprocess.run(["gh", "auth", "token"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if done.returncode == 0 and done.stdout.strip():
                self.source = "the gh CLI"
                return done.stdout.decode().strip()
        return None

    def _remember(self, grant: dict, login: str | None) -> None:
        value = {"client_id": self.client_id, "access_token": grant["access_token"], "login": login}
        if grant.get("refresh_token"):
            value["refresh_token"] = grant["refresh_token"]
        if grant.get("expires_in"):
            value["expires_at"] = int(time.time()) + int(grant["expires_in"])
        self._store(value)

    def login(self) -> str:
        """The device flow: show a code, wait for the person to enter it on github.com."""
        if not self.client_id:
            raise Fail("This Flow server has no GitHub App set up.",
                       "Whoever runs it sets FLOW_GITHUB_CLIENT_ID. Until then, export GH_TOKEN to open pull requests on GitHub.")
        start = self._post_form("/login/device/code", {"client_id": self.client_id})
        if not start.get("device_code"):
            raise Fail("GitHub would not start the sign-in: %s" % (start.get("error_description") or start.get("error") or "no code"),
                       "Is Device Flow enabled in the GitHub App's settings?")
        url, code = start.get("verification_uri", self.web + "/login/device"), start["user_code"]
        copied = copy_to_clipboard(code)
        say()
        panel("Connect GitHub", [
            "",
            "  1. Open   %s" % c(url, "sky", underline=True),
            "  2. Enter  %s%s" % (T.gradient(code, bold=True), c("   copied to the clipboard", "dim") if copied else ""),
            "",
        ], "violet")
        say()
        if confirm("Open the page in your browser now?", True):
            open_browser(url)
        interval = int(start.get("interval") or 5)
        deadline = time.time() + int(start.get("expires_in") or 900)
        with Spinner("Waiting for you to approve on GitHub") as spin:
            while True:
                if time.time() > deadline:
                    raise Fail("The code expired before it was entered.", "Run the command again for a new one.")
                time.sleep(interval)
                grant = self._post_form("/login/oauth/access_token", {
                    "client_id": self.client_id, "device_code": start["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
                error = grant.get("error")
                if grant.get("access_token"):
                    break
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    interval = int(grant.get("interval") or interval + 5)
                    continue
                if error in ("expired_token", "token_expired"):
                    raise Fail("The code expired before it was entered.", "Run the command again for a new one.")
                if error == "access_denied":
                    raise Fail("The sign-in was cancelled on GitHub.")
                if error == "device_flow_disabled":
                    raise Fail("Device Flow is turned off for this GitHub App.",
                               "Whoever owns the app ticks 'Enable Device Flow' in its settings.")
                raise Fail("GitHub refused the sign-in: %s" % (grant.get("error_description") or error or "unknown error"))
            login = self.request("GET", "/user", token=grant["access_token"])[1].get("login")
            self._remember(grant, login)
            spin.done_text = "Signed in to GitHub as %s" % c(login or "you", "violet", bold=True)
        self.source = "the Flow GitHub App"
        return grant["access_token"]

    def logout(self) -> None:
        self._store(None)

    def request(self, method: str, path: str, body=None, token: str | None = None) -> tuple:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "mom/%s" % __version__,
                   "Authorization": "Bearer %s" % token}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.api + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.status, json.loads(res.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8") or "null")
            except ValueError:
                return e.code, None
        except (urllib.error.URLError, OSError) as e:
            raise Fail("Could not reach GitHub (%s)." % getattr(e, "reason", e)) from None

    def install_hint(self, slug: str) -> str:
        if self.source == "the Flow GitHub App" and self.app_slug:
            return "Install the app on %s: %s/apps/%s/installations/new" % (slug, self.web, self.app_slug)
        return "Check that your GitHub sign-in can open pull requests on %s." % slug

    def open_pull_request(self, token: str, slug: str, head: str, base: str, title: str, body: str, draft: bool) -> dict:
        """Opens the pull request, or returns the one already open from this branch."""
        owner = slug.split("/")[0]
        query = urllib.parse.urlencode({"head": "%s:%s" % (owner, head), "base": base, "state": "open"})
        status, found = self.request("GET", "/repos/%s/pulls?%s" % (slug, query), token=token)
        if status == 401:
            raise Fail("GitHub no longer accepts the saved sign-in.", "Sign in again: mom flow login --github")
        if status == 404:
            raise Fail("GitHub does not show %s to this sign-in." % slug, self.install_hint(slug))
        if status == 200 and found:
            return {"number": found[0]["number"], "url": found[0]["html_url"], "created": False}
        status, made = self.request("POST", "/repos/%s/pulls" % slug, token=token,
                                    body={"title": title, "head": head, "base": base, "body": body, "draft": draft})
        if status == 201:
            return {"number": made["number"], "url": made["html_url"], "created": True}
        message = (made or {}).get("message") or "status %d" % status
        errors = "; ".join(e.get("message", "") for e in (made or {}).get("errors", []) if isinstance(e, dict) and e.get("message"))
        if status in (403, 404):
            raise Fail("GitHub would not open the pull request on %s: %s" % (slug, message), self.install_hint(slug))
        raise Fail("GitHub would not open the pull request: %s" % (errors or message))


def copy_to_clipboard(text: str) -> bool:
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(cmd[0]):
            try:
                return subprocess.run(cmd, input=text.encode(), timeout=3, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL).returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
    return False


def can_open_browser() -> bool:
    """True when there is a desktop here to open a browser on. Not over SSH, not on a headless box."""
    if os.environ.get("MOM_NO_BROWSER") or os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    return sys.platform == "darwin" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_browser(url: str) -> bool:
    if not can_open_browser():
        return False
    try:
        import webbrowser
        return bool(webbrowser.open(url))
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════ flow: setup ══


def connect(config: dict, need_token: bool = True) -> tuple:
    """The API for the configured server and what it says about itself."""
    settings = flow_settings(config)
    if not settings["server"]:
        raise Fail("No Flow server is set up yet.", "Connect to one: mom flow login")
    api = Api(settings["server"], settings["token"])
    info = api.call("GET", "/api/v1/cli", timeout=20)
    if need_token and info.get("auth_required"):
        if not settings["token"]:
            raise Fail("This Flow server needs an upload key.", "Add it: mom flow login")
        api.call("GET", "/api/v1/cli/auth", timeout=20)
    return api, info


def connect_or_ask(config: dict) -> tuple:
    """Like connect(), but a person at a terminal is asked for the server or key that is missing."""
    settings = flow_settings(config)
    if not T.interactive:
        return connect(config)
    if not settings["server"]:
        note("mom is not connected to a Flow server yet.")
        settings["server"] = normalize_server(ask("Flow server"))
    api = Api(settings["server"], settings["token"])
    info = api.call("GET", "/api/v1/cli", timeout=20)
    if info.get("auth_required"):
        try:
            if not api.token:
                raise Fail("no key")
            api.call("GET", "/api/v1/cli/auth", timeout=20)
        except Fail:
            note("%s needs an upload key. Whoever runs the server has it." % c(api.server, "sky"))
            api.token = ask("Upload key", secret=True)
            api.call("GET", "/api/v1/cli/auth", timeout=20)
            ok("The upload key works")
    saved = config.setdefault("flow", {})
    if (saved.get("server"), saved.get("token")) != (api.server, api.token) and not os.environ.get("MOM_FLOW_TOKEN"):
        saved.update({"server": api.server, "token": api.token})
        save_config(config)
    return api, info


def cmd_login(args) -> int:
    flow_banner(compact=True)
    config = load_config()
    saved = flow_settings(config)
    server = args.server or saved["server"]
    if not server or (T.interactive and not args.server and not args.token and not args.github):
        if not T.interactive:
            raise Fail("Name the Flow server.", "mom flow login --server https://flow.example.com --token <upload key>")
        server = ask("Flow server", server)
    server = normalize_server(server)
    api = Api(server)
    with Spinner("Looking for Flow at %s" % c(server, "sky")) as spin:
        info = api.call("GET", "/api/v1/cli", timeout=20)
        spin.done_text = "Found Flow at %s" % c(server, "sky")
    token = args.token or (saved["token"] if server == saved["server"] else "")
    if info.get("auth_required"):
        if token:
            try:
                Api(server, token).call("GET", "/api/v1/cli/auth", timeout=20)
            except Fail:
                if args.token:
                    raise
                token = ""
        if not token:
            if not T.interactive:
                raise Fail("This Flow server needs an upload key.", "mom flow login --server %s --token <upload key>" % server)
            detail("Uploads need a key. Whoever runs the server has it (start.sh prints where it is kept).")
            token = ask("Upload key", secret=True)
            Api(server, token).call("GET", "/api/v1/cli/auth", timeout=20)
        ok("The upload key works")
    config.setdefault("flow", {}).update({"server": server, "token": token})
    save_config(config)
    ok("Saved to %s" % c(tilde(config_path()), "dim"))

    app = info.get("github") or {}
    gh = GitHub(config, app.get("client_id"), app.get("app_slug"))
    if args.no_github:
        pass
    elif app.get("client_id"):
        current = gh.token()
        if current and gh.source != "the Flow GitHub App" and not args.github:
            ok("GitHub: using %s" % gh.source)
        elif current and not args.github:
            ok("GitHub: signed in as %s" % c(gh.saved.get("login") or "you", "violet", bold=True))
        elif args.github or (T.interactive and confirm("Connect GitHub, so mom can open the pull request there too?", True)):
            gh.login()
    elif gh.token():
        ok("GitHub: using %s" % gh.source)
    else:
        note("GitHub is not connected: pull requests will be opened in Flow only.")
        detail("The server has no GitHub App yet. Export GH_TOKEN, or install the gh CLI, to open them on GitHub too.")
    say()
    say("  Next: %s in a repository." % c("mom flow pr", "mint", bold=True))
    say()
    return 0


def cmd_server(args) -> int:
    """Shows the Flow server mom talks to, or sets it. Setting it does not need the server to be up."""
    config = load_config()
    if not args.url:
        server = flow_settings(config)["server"]
        say(server or "No Flow server is set. Set one with: mom flow server https://<your flow>")
        return 0 if server else 1
    server = normalize_server(args.url)
    flow = config.setdefault("flow", {})
    if flow.get("server") != server:
        # A key belongs to the server it was issued by.
        flow.pop("token", None)
    flow["server"] = server
    save_config(config)
    ok("mom flow now talks to %s" % c(server, "sky"))
    return 0


def cmd_logout(args) -> int:
    config = load_config()
    flow = config.get("flow") or {}
    if args.github:
        flow.pop("github", None)
        what = "the GitHub sign-in"
    else:
        flow.pop("token", None)
        flow.pop("github", None)
        what = "the upload key and the GitHub sign-in"
    config["flow"] = flow
    save_config(config)
    ok("Removed %s from %s" % (what, tilde(config_path())))
    return 0


# ═══════════════════════════════════════════════════════════════════ flow pr ══


def choose_sessions(args, repo: Repo, sessions: list, earlier: set) -> list:
    """Which sessions go with the pull request: asked, or taken from --sessions."""
    if not sessions:
        note("No agent sessions were recorded in this repository.")
        detail("Looked for %s sessions." % (" and ".join(sorted(which_agents(args.agents))) if which_agents(args.agents) else all_agents()))
        return []
    want = (args.sessions or "").strip()
    if want in ("none", "all", "auto") or (not want and (args.yes or not T.interactive)):
        picked = [] if want == "none" else sessions if want == "all" else [
            s for s in sessions if s.id in earlier or s.suggested]
    elif want:
        picked = []
        for token in [t for t in want.split(",") if t.strip()]:
            matches = [s for s in sessions if s.id.startswith(token.strip())]
            if len(matches) != 1:
                raise Fail("%r matches %s here." % (token, plural(len(matches), "session")),
                           "List them with: mom flow sessions")
            picked.append(matches[0])
    else:
        checked = {i for i, s in enumerate(sessions) if s.id in earlier or (not earlier and s.suggested)}
        chosen = pick_many("Which agent sessions wrote these changes?", sessions, checked, session_row)
        if chosen is None:
            raise KeyboardInterrupt
        picked = [sessions[i] for i in chosen]
    if picked:
        ok("%s attached" % plural(len(picked), "session"))
        for s in picked:
            detail("%s  %s" % (clip(s.label, T.width - 44), c("%s  %s" % (s.harness, when(s.ended)), "faint")))
    else:
        note("No sessions attached. The review will show the diff without the agent's side of it.")
    return picked


def cmd_pr(args) -> int:
    flow_banner()
    config = load_config()

    # ── 1. what changed ──────────────────────────────────────────────────────
    stepper(0)
    repo = Repo(base=args.base, slug=args.repo)
    if not repo.branch:
        raise Fail("HEAD is detached.", "Check out a branch first: git switch -c <name>")
    with Spinner("Comparing with %s" % c(repo.base_ref, "sky")) as spin:
        fresh = repo.refresh_base()
        repo.load()
        spin.done_text = "%s  %s %s %s" % (c(repo.name, bold=True), c(repo.branch, "sky"), glyph("→", "->"), c(repo.base, "sky"))
    if not fresh:
        warn("Could not fetch %s; comparing with the copy from the last fetch." % repo.base_ref)
    if not repo.commits:
        say()
        note("Nothing to open: every commit here is already on %s." % c(repo.base_ref, "sky"))
        detail("Commit your work first. mom opens a pull request for commits, not for uncommitted changes.")
        say()
        return 0
    ok("%s not on %s   %s %s across %s" % (
        c(plural(len(repo.commits), "commit"), bold=True), c(repo.base_ref, "sky"),
        c("+" + format(repo.additions, ","), "green"), c(glyph("−", "-") + format(repo.deletions, ","), "red"),
        plural(repo.files, "file")))
    for commit in repo.commits[-6:] if len(repo.commits) > 7 else repo.commits:
        say("      %s  %s" % (c(commit["sha"][:7], "amber"), clip(commit["subject"], T.width - 18)))
    if len(repo.commits) > 7:
        detail("  and %d earlier" % (len(repo.commits) - 6))
    if repo.dirty:
        warn("%s with uncommitted changes will not be part of this pull request." % plural(repo.dirty, "file"))

    api, info = connect_or_ask(config)
    existing = (api.call("GET", "/api/v1/prs?" + urllib.parse.urlencode({"repo": repo.name, "branch": repo.branch}))
                .get("items") or [None])[0]
    if existing:
        note("Updating pull request %s, open since %s." % (c("#%s" % existing["number"], "amber", bold=True), when(existing["created_at"])))

    # ── 2. which sessions ────────────────────────────────────────────────────
    stepper(1)
    with Spinner("Reading agent sessions") as spin:
        sessions = find_sessions(repo, which_agents(args.agents))
        spin.done_text = "%s recorded in this repository%s" % (
            plural(len(sessions), "agent session"), c("  " + by_agent(sessions), "dim") if sessions else "")
    mention_skipped()
    picked = choose_sessions(args, repo, sessions, set(existing["sessions"]) if existing else set())

    title = args.title or (existing or {}).get("title") or default_title(repo)
    if T.interactive and not args.title and not args.yes:
        say()
        title = ask("Title", title)
    body = args.body if args.body is not None else (existing or {}).get("body") or (
        repo.commit_body(repo.commits[0]["sha"]) if len(repo.commits) == 1 else "")

    # ── 3. publish ───────────────────────────────────────────────────────────
    stepper(2)
    app = info.get("github") or {}
    gh = GitHub(config, app.get("client_id"), app.get("app_slug"))
    gh_token = None
    on_github = bool(repo.remote and repo.slug and repo.host == "github.com") and not args.no_github
    if on_github:
        gh_token = gh.token()
        if not gh_token and app.get("client_id") and T.interactive and not args.yes:
            if confirm("Sign in to GitHub, so the pull request is opened there too?", True):
                gh_token = gh.login()
    head_branch = repo.branch
    if gh_token and repo.branch == repo.base:
        # GitHub needs a branch to open the pull request from; the commits are on the mainline's name.
        suggestion = "mom/" + (re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "changes")
        head_branch = args.branch or (ask("Branch to push these commits to", suggestion) if T.interactive and not args.yes else suggestion)

    uploads = [u for s in picked for u in s.uploads()]
    rows = [
        ("Title", c(clip(title, T.width - 22), bold=True)),
        ("Changes", "%s, %s %s in %s" % (plural(len(repo.commits), "commit"), c("+%s" % format(repo.additions, ","), "green"),
                                         c("%s%s" % (glyph("−", "-"), format(repo.deletions, ",")), "red"), plural(repo.files, "file"))),
        ("Sessions", "%s%s" % (plural(len(picked), "session"),
                               " (%s on disk)" % human_size(sum(s.size for s in picked)) if picked else "")),
        ("Flow", c(api.server, "sky")),
    ]
    if gh_token:
        rows.append(("GitHub", "push %s, open the pull request on %s" % (c(head_branch, "sky"), c(repo.slug, bold=True))))
    elif on_github:
        rows.append(("GitHub", c("not connected: the pull request is opened in Flow only", "dim")))
    panel("Update pull request #%s" % existing["number"] if existing else "Open pull request", [""] + table(rows) + [""], "mint")
    if picked and not args.no_redact:
        detail("Transcripts are trimmed, and credentials in known formats blanked, before upload.")
    say()
    if args.dry_run:
        note("Dry run: nothing was sent.")
        return 0
    if not args.yes:
        if not T.interactive:
            raise Fail("Not publishing without a yes.", "Add --yes to publish from a script, or run mom in a terminal.")
        if not confirm("Publish?", True):
            note("Nothing was sent.")
            return 0
        say()

    # Sessions first: the pull request appears in Flow once its trace is already there.
    if uploads:
        upload_sessions(api, uploads, slim=not args.full_transcripts, blank=not args.no_redact)

    with Spinner("Opening the pull request in Flow") as spin:
        payload = {
            "repo": repo.name, "repo_url": repo.web_url, "title": title, "body": body,
            "author": repo.author, "branch": repo.branch, "base": repo.base,
            "base_sha": repo.merge_base, "head_sha": repo.head,
            "commits": repo.commits, "patch": repo.patch(), "sessions": [s.id for s in picked],
            # Which agents wrote it. Flow reads the same from the sessions once it has them.
            "harness": " + ".join(dict.fromkeys(s.harness for s in picked)) or "Unknown agent",
            "cli_version": __version__,
        }
        if gh.saved.get("login"):
            payload["author_login"] = gh.saved["login"]
        result = api.call("POST", "/api/v1/prs", payload, timeout=300)
        pr = result["pr"]
        verb = "opened" if result["created"] else "updated to revision %d" % result["revision"] if result["new_revision"] else "refreshed"
        spin.done_text = "Pull request %s %s in Flow" % (c("#%s" % pr["number"], "amber", bold=True), verb)
    if result.get("missing_sessions"):
        warn("Flow could not read %s it was sent." % plural(len(result["missing_sessions"]), "session"))
    review_url = api.server + pr["path"]

    if gh_token:
        try:
            link = publish_to_github(gh, gh_token, repo, head_branch, title, body, review_url, picked, args.draft)
            pr = api.call("PATCH", "/api/v1/prs/%s" % pr["id"], {"github": {"number": link["number"], "url": link["url"]}})
        except Fail as e:
            # The review exists in Flow either way; say what stopped the GitHub half and carry on.
            warn("%s" % e)
            if e.hint:
                detail(e.hint)

    # ── 4. review ────────────────────────────────────────────────────────────
    stepper(3)
    lines = ["", "  " + c(clip(title, T.width - 12), bold=True),
             "  " + c("%s #%s" % (pr["repo"], pr["number"]), "dim"), "",
             "  " + c(glyph("➜ ", "> "), "mint", bold=True) + c(review_url, "mint", underline=True)]
    if pr.get("github"):
        lines.append("  " + c(glyph("➜ ", "> "), "violet", bold=True) + c(pr["github"]["url"], "violet", underline=True))
    panel("Ready for review", lines + [""], "mint")
    say()
    if not args.no_open and open_browser(review_url):
        detail("Opened in your browser.")
        say()
    return 0


def upload_sessions(api: Api, uploads: list, slim: bool, blank: bool) -> None:
    prepared, redactions, raw, unread = [], 0, 0, []
    with Spinner("Preparing %s" % plural(len(uploads), "session file")) as spin:
        for upload in uploads:
            try:
                data, n, size = upload.prepare(slim, blank)
            except Exception:
                unread.append(upload.name)
                continue
            redactions += n
            raw += size
            if data.strip():
                prepared.append({"name": upload.name, "data": data, "size": len(data),
                                 "sha256": hashlib.sha256(data).hexdigest()})
        sent = sum(f["size"] for f in prepared)
        spin.done_text = "%s prepared: %s%s" % (
            plural(len(prepared), "session file"), human_size(sent),
            c("  trimmed from %s" % human_size(raw), "dim") if sent < raw * 0.95 else "")
    if unread:
        warn("%s could not be read and %s left out: %s" % (
            plural(len(unread), "session file"), "was" if len(unread) == 1 else "were", clip(", ".join(unread), 60)))
    if redactions:
        ok("%s blanked out of the transcripts" % plural(redactions, "credential"))
    check = api.call("POST", "/api/v1/uploads/check",
                     {"files": [{k: f[k] for k in ("name", "size", "sha256")} for f in prepared]})
    needed = [f for f in prepared if f["name"] in set(check.get("needed", []))]
    if not needed:
        ok("Flow already has these session files")
        return
    total = sum(f["size"] for f in needed)
    done = 0
    live = T.out_tty and T.depth > 0
    for index, f in enumerate(needed, 1):
        packed = gzip.compress(f["data"], 6)

        def progress(sent: int, size: int, base: int = done, f: dict = f) -> None:
            if live:
                fraction = (base + f["size"] * sent / max(size, 1)) / max(total, 1)
                sys.stdout.write("\r\x1b[2K  %s %s %s  %s" % (
                    c(glyph("↑", "^"), "sky", bold=True), bar(fraction), c("%3d%%" % int(fraction * 100), bold=True),
                    c("%d/%d  %s" % (index, len(needed), clip(f["name"], 34)), "dim")))
                sys.stdout.flush()

        try:
            api.put("/api/v1/uploads/" + urllib.parse.quote(f["name"]), packed,
                    {"Content-Type": "application/x-ndjson", "Content-Encoding": "gzip"}, progress)
        finally:
            if live:
                sys.stdout.write("\r\x1b[2K")
                sys.stdout.flush()
        done += f["size"]
    ok("%s uploaded  %s" % (plural(len(needed), "session file"), c(human_size(total), "dim")))


def publish_to_github(gh: GitHub, token: str, repo: Repo, head: str, title: str, body: str,
                      review_url: str, sessions: list, draft: bool) -> dict:
    say("  %s Pushing %s to %s" % (c(glyph("↑", "^"), "sky", bold=True), c(head, "sky"), repo.remote))
    command = ["git", "push", "--quiet"] + (["--set-upstream"] if head == repo.branch else [])
    push = subprocess.run(command + [repo.remote, "HEAD:refs/heads/%s" % head], cwd=repo.root,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if push.returncode != 0:
        raise Fail("git push failed: %s" % push.stderr.decode("utf-8", "replace").strip()[:300],
                   "Push the branch yourself, then run mom flow pr again to open it on GitHub.")
    parts = [body.strip(), "---"] if body.strip() else []
    parts.append("**Review in Flow:** %s" % review_url)
    if sessions:
        parts.append("Written in %s (%s): %s" % (plural(len(sessions), "agent session"), by_agent(sessions),
                                                 "; ".join("_%s_" % clip(s.label, 80) for s in sessions[:5])))
    with Spinner("Opening the pull request on GitHub") as spin:
        link = gh.open_pull_request(token, repo.slug, head, repo.base, title, "\n\n".join(parts), draft)
        spin.done_text = "Pull request %s %s on GitHub" % (
            c("#%s" % link["number"], "violet", bold=True), "opened" if link["created"] else "was already open")
    return link


# ═════════════════════════════════════════════════════════ flow: the others ══


def cmd_sessions(args) -> int:
    flow_banner(compact=True)
    repo = Repo(base=args.base)
    repo.load()
    agents = which_agents(args.agents)
    sessions = find_sessions(repo, agents)
    mention_skipped()
    if not sessions:
        note("No agent sessions were recorded in %s." % c(tilde(repo.root), "sky"))
        detail("Looked for %s sessions." % (" and ".join(sorted(agents)) if agents else all_agents()))
        return 0
    say("  %s in %s  %s" % (c(plural(len(sessions), "agent session"), bold=True), c(repo.name, "sky"),
                            c(by_agent(sessions), "dim")))
    say()
    for s in sessions:
        head, sub = session_row(s, T.width - 8)
        mark = c(glyph("◆", "*"), "mint") if s.suggested else c(glyph("◇", "-"), "faint")
        say("  %s %s" % (mark, head))
        say("    %s" % clip_ansi(sub, T.width - 6))
        say("    %s" % c(s.id, "faint"))
    say()
    detail("%s marks the sessions mom flow pr would tick for %s commits ahead of %s." % (
        glyph("◆", "*"), len(repo.commits), repo.base_ref))
    say()
    return 0


def cmd_status(args) -> int:
    flow_banner(compact=True)
    config = load_config()
    settings = flow_settings(config)
    rows = [("mom", "v%s  %s" % (__version__, c(tilde(os.path.realpath(sys.argv[0])), "dim"))),
            ("config", c(tilde(config_path()), "dim"))]
    info = None
    if not settings["server"]:
        rows.append(("Flow", c("not set up", "amber") + c("   mom flow login", "dim")))
    else:
        try:
            api, info = connect(config, need_token=False)
            state = c("reachable", "green")
            if info.get("auth_required"):
                try:
                    api.call("GET", "/api/v1/cli/auth", timeout=20)
                    state += c(", upload key accepted", "green")
                except Fail:
                    state += c(", upload key missing or wrong", "amber")
            rows.append(("Flow", "%s  %s" % (c(settings["server"], "sky"), state)))
            if info.get("version") != __version__:
                rows.append(("", c("The server has mom v%s. Update with: mom update" % info.get("version"), "amber")))
        except Fail as e:
            rows.append(("Flow", "%s  %s" % (c(settings["server"], "sky"), c(str(e), "red"))))
    app = (info or {}).get("github") or {}
    gh = GitHub(config, app.get("client_id"), app.get("app_slug"))
    if gh.token():
        who = " as %s" % gh.saved["login"] if gh.source == "the Flow GitHub App" and gh.saved.get("login") else ""
        rows.append(("GitHub", c("connected through %s%s" % (gh.source, who), "green")))
    else:
        rows.append(("GitHub", c("not connected", "amber") + c(
            "   mom flow login --github" if app.get("client_id") else "   the server has no GitHub App yet", "dim")))
    try:
        repo = Repo()
        repo.load()
        rows.append(("repository", "%s  %s %s %s" % (c(repo.name, bold=True), c(repo.branch or "(detached)", "sky"),
                                                    glyph("→", "->"), c(repo.base_ref, "sky"))))
        rows.append(("ahead", "%s, %s %s" % (plural(len(repo.commits), "commit"), c("+%d" % repo.additions, "green"),
                                             c("%s%d" % (glyph("−", "-"), repo.deletions), "red"))))
        found = find_sessions(repo)
        rows.append(("sessions", plural(len(found), "agent session") + " recorded here"
                     + (c("  " + by_agent(found), "dim") if found else "")))
    except Fail as e:
        rows.append(("repository", c(str(e), "dim")))
    for line in table(rows):
        say("  " + line)
    say()
    return 0


def cmd_open(args) -> int:
    config = load_config()
    repo = Repo()
    api, _ = connect(config, need_token=False)
    items = api.call("GET", "/api/v1/prs?" + urllib.parse.urlencode({"repo": repo.name, "branch": repo.branch})).get("items")
    if not items:
        raise Fail("There is no pull request in Flow for %s on %s." % (repo.branch, repo.name), "Open one: mom flow pr")
    url = api.server + items[0]["path"]
    say("  %s %s" % (c(glyph("➜", ">"), "mint", bold=True), c(url, "mint", underline=True)))
    open_browser(url)
    return 0


def cmd_update(args) -> int:
    config = load_config()
    settings = flow_settings(config)
    if not settings["server"]:
        raise Fail("No Flow server is set up yet, so there is nowhere to update from.", "mom flow login")
    api = Api(settings["server"])
    info = api.call("GET", "/api/v1/cli", timeout=20)
    target = Path(os.path.realpath(sys.argv[0]))
    current = hashlib.sha256(target.read_bytes()).hexdigest()
    if info["sha256"] == current:
        ok("mom v%s is up to date" % __version__)
        return 0
    req = urllib.request.Request(settings["server"] + "/cli/mom", headers=api.headers())
    with urllib.request.urlopen(req, timeout=60) as res:
        script = res.read()
    if hashlib.sha256(script).hexdigest() != info["sha256"] or not script.startswith(b"#!"):
        raise Fail("The download does not match what the server announced. Nothing was changed.")
    tmp = target.with_name(target.name + ".new")
    tmp.write_bytes(script)
    os.chmod(str(tmp), 0o755)
    os.replace(str(tmp), str(target))
    ok("Updated mom v%s %s v%s" % (__version__, glyph("→", "->"), info["version"]))
    return 0


# ════════════════════════════════════════════════════════════════════ help ══


def usage(rows: list) -> None:
    size = max(width_of(a) for a, _ in rows)
    for name, text in rows:
        say("    %s  %s" % (c(pad(name, size), "mint", bold=True), c(text, "dim")))


def help_mom() -> int:
    mom_banner()
    say("  %s" % c("Usage", bold=True))
    say("    mom %s %s" % (c("<product>", "sky"), c("<command>", "mint")))
    say()
    say("  %s" % c("Products", bold=True))
    usage([("flow", "Guided review for pull requests written by coding agents")])
    say()
    say("  %s" % c("Commands", bold=True))
    usage([("update", "Get the newest mom from your Flow server"),
           ("version", "Print the version"),
           ("help", "Show this")])
    say()
    say("  Start with %s" % c("mom flow pr", "mint", bold=True))
    say()
    return 0


def help_flow() -> int:
    flow_banner()
    say("  %s" % c("Usage", bold=True))
    say("    mom flow %s %s" % (c("<command>", "mint"), c("[options]", "dim")))
    say()
    say("  %s" % c("Commands", bold=True))
    usage([
        ("pr", "Open a pull request for your unmerged commits"),
        ("sessions", "List the agent sessions recorded here"),
        ("open", "Open this branch's pull request in Flow"),
        ("status", "Show the server, the sign-ins and what is ahead"),
        ("login", "Connect to a Flow server and to GitHub"),
        ("logout", "Forget the upload key and the GitHub sign-in"),
        ("server", "Show or set the Flow server's address"),
        ("hooks", "install | uninstall | status: record exact file changes as sessions run"),
        ("decide", "Record a decision in the running session's log (for agents)"),
    ])
    say()
    say("  %s" % c("Options for pr", bold=True))
    usage([
        ("--base <branch>", "Mainline to compare with (default: the remote's)"),
        ("--title <text>", "Title (default: asked, starting from the commits)"),
        ("--body <text>", "Description"),
        ("--sessions <which>", "auto, all, none, or ids (default: asked)"),
        ("--agents <which>", "Only these agents' sessions: %s (default: all)" % ", ".join(AGENTS)),
        ("--yes", "Ask nothing and publish"),
        ("--dry-run", "Show what would be sent; send nothing"),
        ("--draft", "Open the GitHub pull request as a draft"),
        ("--no-github", "Open it in Flow only"),
        ("--repo <owner/name>", "GitHub repository, if the remote does not say"),
        ("--branch <name>", "Branch to push to when you are on the mainline"),
        ("--no-open", "Do not open the browser at the end"),
        ("--full-transcripts", "Send session files whole, not trimmed"),
        ("--no-redact", "Do not blank credentials in transcripts"),
    ])
    say()
    return 0


# ════════════════════════════════════════════════════════════════════ main ══


class Parser(argparse.ArgumentParser):
    """argparse, with its complaints in mom's own voice instead of a usage dump."""

    def error(self, message: str):  # type: ignore[override]
        raise Fail("mom flow did not understand that: %s." % message.rstrip("."), "See: mom flow help")


def flow_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="mom flow", add_help=False)
    sub = parser.add_subparsers(dest="command", parser_class=Parser)

    pr = sub.add_parser("pr", add_help=False)
    pr.add_argument("--base")
    pr.add_argument("--title")
    pr.add_argument("--body")
    pr.add_argument("--sessions")
    pr.add_argument("--agents")
    pr.add_argument("--repo")
    pr.add_argument("--branch")
    pr.add_argument("-y", "--yes", action="store_true")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--draft", action="store_true")
    pr.add_argument("--no-github", action="store_true")
    pr.add_argument("--no-open", action="store_true")
    pr.add_argument("--full-transcripts", action="store_true")
    pr.add_argument("--no-redact", action="store_true")
    pr.set_defaults(run=cmd_pr)

    sessions = sub.add_parser("sessions", add_help=False)
    sessions.add_argument("--base")
    sessions.add_argument("--agents")
    sessions.set_defaults(run=cmd_sessions)

    login = sub.add_parser("login", add_help=False)
    login.add_argument("--server")
    login.add_argument("--token")
    login.add_argument("--github", action="store_true")
    login.add_argument("--no-github", action="store_true")
    login.set_defaults(run=cmd_login)

    logout = sub.add_parser("logout", add_help=False)
    logout.add_argument("--github", action="store_true")
    logout.set_defaults(run=cmd_logout)

    server = sub.add_parser("server", add_help=False)
    server.add_argument("url", nargs="?")
    server.set_defaults(run=cmd_server)

    hooks = sub.add_parser("hooks", add_help=False)
    hooks.add_argument("action", nargs="?", choices=["install", "uninstall", "status", "print"])
    hooks.add_argument("--user", action="store_true")
    hooks.add_argument("-y", "--yes", action="store_true")
    hooks.set_defaults(run=cmd_hooks)

    decide = sub.add_parser("decide", add_help=False)
    decide.add_argument("--title", required=True)
    decide.add_argument("--because")
    decide.add_argument("--events")
    decide.add_argument("--changes")
    decide.add_argument("--assume", action="append")
    decide.add_argument("--expect")
    decide.add_argument("--verify")
    decide.add_argument("--session")
    decide.add_argument("--id")
    decide.set_defaults(run=cmd_decide)

    for name, run in (("status", cmd_status), ("open", cmd_open), ("update", cmd_update)):
        sub.add_parser(name, add_help=False).set_defaults(run=run)
    return parser


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass
    if argv[:2] == ["flow", "hook"]:
        return hook_main()  # run by Claude Code, many times a session: nothing printed, never an error
    wants_help = any(a in ("-h", "--help") for a in argv)
    try:
        if not argv or argv[0] in ("help", "-h", "--help"):
            return help_mom()
        if argv[0] in ("version", "-v", "-V", "--version"):
            say("mom %s" % __version__)
            return 0
        if argv[0] == "update":
            return cmd_update(None)
        if argv[0] != "flow":
            raise Fail("mom has no %r." % argv[0], "Try: mom flow pr")
        rest = argv[1:]
        if not rest or wants_help or rest[0] == "help":
            return help_flow()
        args = flow_parser().parse_args(rest)
        return args.run(args)
    except Fail as e:
        say()
        say("  %s %s" % (c(glyph("✖", "x"), "red", bold=True), e))
        if e.hint:
            say("    " + c(e.hint, "dim"))
        say()
        return 1
    except KeyboardInterrupt:
        sys.stdout.write("\x1b[?25h" if T.out_tty else "")
        say()
        say("  " + c("Cancelled. Nothing more was sent.", "dim"))
        return 130


if __name__ == "__main__":
    sys.exit(main())
