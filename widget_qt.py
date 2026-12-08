#!/usr/bin/env python3
# Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
"""KeepTheScriptFlow floating widget (widget_qt.py) -- PySide6/Qt rebuild.

A small frameless, always-on-top window on the Windows desktop: the
full script list up front, an ask box on top of it, and a
status/output area. It talks to the local server on
http://127.0.0.1:8422 with the same bearer token as the dashboard.

Behavior is identical to widget.pyw (Tkinter): the same endpoints,
payloads, confirmation rules, ask parsing, recents/pins, and
run-tracking semantics. Only the look changes (Fluent blue Qt theme,
3D PNG Kip face, QSystemTrayIcon tray). See
qt-redesign/DESIGN.md for the spec.

THE LIST IS THE PRIMARY PATH. On startup the widget loads the full
script list from GET /api/scripts and shows every script as a
clickable row (number + name + one-line description + Run button).
Clicking a row runs that script directly through POST /api/run, with
a confirmation popup for mutating scripts. That path uses only the
list and run endpoints -- it does NOT depend on the router, the
embeddings, or any model. The ask box (POST /api/ask) is a
convenience on top; the list is the fallback that always works.

Row numbers are stable scan-order numbers: pinned scripts move to
the top of the display, but their numbers do not change, so typing a
number always runs the same script.

Fuzzy first, zero model cost: as the user types in the ask box, the
visible list live-filters by fuzzy match (difflib + substring +
acronym, the same scoring as server.py -- keep the two in sync).
Enter runs the top match when its fuzzy score is good enough, and
only after confirmation if it is mutating; otherwise Enter asks the
server router (keyword -> fuzzy -> embeddings -> LLM).

The widget also polls GET /api/activity every 2 s while idle and
lets it drive Kip's face/status (the Tkinter widget ignored it; the
web page already uses it). Local run/ask state still wins while a
run is in flight.

The token is asked for once with a masked entry, kept in memory only
for this session, sent only as an Authorization: Bearer header, and
never written to a file, a URL, or a log. Forget token clears it.

Run it with start-widget-qt.ps1 (pythonw, no console window), or:
    pythonw widget_qt.py
Flags: --self-test (headless logic checks only -- ask parsing, plan
building, confirmation-expiry logic, API-client URL/payload
construction against no server -- prints PASS/FAIL lines and exits
without creating a window).

Ctrl+Alt+K (Windows) shows/hides the widget; Ctrl+Alt+J is a backup.
The header X quits; the menu offers Hide and Quit.
"""

import argparse
import ctypes
import ctypes.wintypes
import difflib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, Signal, QObject
from PySide6.QtGui import (QBrush, QColor, QCursor, QFont, QIcon, QPainter,
                           QPen, QPixmap, QAction)
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QPlainTextEdit,
                               QPushButton, QScrollArea, QSystemTrayIcon,
                               QVBoxLayout, QWidget, QGraphicsDropShadowEffect)

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = "http://127.0.0.1:8422"
POSITION_FILE = os.path.join(HERE, "widget-position.json")
CACHE_FILE = os.path.join(HERE, "widget-scripts-cache.json")
TRAY_ICON_FILE = os.path.join(HERE, "kip.ico")
WIDTH, HEIGHT = 340, 500
SERVER_RETRY_SECONDS = 30
SERVER_RETRY_INTERVAL = 2
ASK_TIMEOUT = 300  # the router may load a model on first use
RUN_TIMEOUT = 330
FUZZY_ACCEPT = 0.6   # same as server.py -- keep in sync
FUZZY_SHOW = 0.3     # show a row in the live filter at this score
CONFIRM_TIMEOUT = 60  # seconds; same as server.py -- keep in sync
ASK_HINT = "Ask Kip, or type a number / all"

# ---------------------------------------------------------------- look
# All style values live here -- one place to tweak the look.
# Fluent-style blue palette, deepened from the Tkinter THEME.
THEME = {
    "font": "Segoe UI",
    "font_mono": "Consolas",
    "header_bg": "#1E40AF",    # deep blue - header + window edge
    "header_hover": "#3B82F6",
    "body_bg": "#EAF2FB",      # pale blue - main body
    "card_bg": "#FFFFFF",      # script rows
    "card_border": "#D7E3F4",
    "text": "#0F2A4A",
    "muted": "#64748B",
    "text_on_dark": "#FFFFFF",
    "subtle_on_dark": "#BFDBFE",
    "accent": "#2563EB",        # blue - Run buttons, highlights
    "accent_dark": "#1D4ED8",
    "success": "#16A34A",
    "error": "#DC2626",
    "warn": "#D97706",
    "bubble_bg": "#DBEAFE",    # speech bubble (ask + answers)
    "bubble_text": "#1E3A5F",
    "output_bg": "#0F2A4A",    # script-output console
    "output_fg": "#DBEAFE",
    "face": "#93C5FD",         # Kip's face
    "face_outline": "#1E40AF",
    "face_dark": "#0F2A4A",    # eyes / smile
    "cheek": "#60A5FA",
    "select_bg": "#DBEAFE",    # selected row (light tint of accent)
    "row_hover": "#EFF6FF",
    "star": "#F59E0B",
    "star_off": "#94A3B8",
    "btn_hover": "#E0EBF9",
    "btn_disabled_bg": "#E2E8F0",
    "btn_disabled_fg": "#94A3B8",
    "accent_disabled": "#93C5FD",
}
ROW_BG = THEME["card_bg"]
SELECT_BG = THEME["select_bg"]


def _is_windows():
    return os.name == "nt"


def build_stylesheet():
    """Application stylesheet from THEME. Object-name selectors so
    only the intended widgets pick each rule up."""
    t = THEME
    lines = [
        "QWidget { color: " + t["text"] + "; }",
        "QFrame#mainFrame { background-color: " + t["body_bg"] + ";"
        " border-radius: 18px; }",
        "QFrame#headerFrame { background-color: " + t["header_bg"] + ";"
        " border-top-left-radius: 18px; border-top-right-radius: 18px; }",
        "QFrame#bubbleFrame { background-color: " + t["bubble_bg"] + ";"
        " border-radius: 8px; }",
        "QLabel#titleLabel { color: " + t["text_on_dark"] + ";"
        " font-size: 14pt; font-weight: bold; background: transparent; }",
        "QLabel#subtitleLabel { color: " + t["subtle_on_dark"] + ";"
        " font-size: 9pt; background: transparent; }",
        "QLabel#answerLabel { color: " + t["bubble_text"] + ";"
        " background: transparent; }",
        "QLabel { background: transparent; }",
        "QLineEdit#askEntry { background: " + t["card_bg"] + ";"
        " border: 1px solid " + t["card_border"] + "; border-radius: 6px;"
        " padding: 4px; font-size: 10pt; color: " + t["text"] + "; }",
        "QLineEdit#askEntry:focus { border: 2px solid " + t["accent"] + "; }",
        "QPushButton#accentButton { background: " + t["accent"] + ";"
        " color: " + t["text_on_dark"] + "; font-weight: bold;"
        " border: 1px solid " + t["accent"] + "; border-radius: 6px;"
        " padding: 4px 10px; }",
        "QPushButton#accentButton:hover { background: " + t["accent_dark"]
        + "; }",
        "QPushButton#accentButton:pressed { background: "
        + t["accent_dark"] + "; }",
        "QPushButton#accentButton:disabled { background: "
        + t["accent_disabled"] + "; }",
        "QPushButton#plainButton { background: " + t["card_bg"] + ";"
        " color: " + t["text"] + "; border: 1px solid "
        + t["card_border"] + "; border-radius: 6px; padding: 4px 10px; }",
        "QPushButton#plainButton:hover { background: " + t["btn_hover"]
        + "; }",
        "QPushButton#headerButton { background: transparent;"
        " color: " + t["text_on_dark"] + "; border: none;"
        " font-weight: bold; font-size: 13pt; padding: 2px 6px; }",
        "QPushButton#headerButton:hover { background: "
        + t["header_hover"] + "; }",
        "QPlainTextEdit#console { background: " + t["output_bg"] + ";"
        " color: " + t["output_fg"] + "; border-radius: 6px;"
        " font-family: " + t["font_mono"] + "; font-size: 9pt; }",
        "QScrollArea#listScroll { border: none; background: transparent; }",
        "QScrollArea#listScroll QWidget { background: transparent; }",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- fuzzy
# Fuzzy matching (Flow-Launcher style, stdlib difflib) -- the same
# formula as server.py, kept in sync so the widget's live filter
# agrees with the router.


def _normalize(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _stem_words(name):
    stem = os.path.splitext(name)[0]
    stem = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", stem) if w]


def _fuzzy_candidate_score(query, cand):
    """(score 0..1, matched_text) for one candidate text. Best of
    whole-string ratio, substring, and acronym initials."""
    if not query or not cand:
        return 0.0, ""
    best = difflib.SequenceMatcher(None, query, cand).ratio()
    best_text = cand
    if len(query) >= 4 and query in cand:
        score = 0.6 + 0.4 * (len(query) / len(cand))
        if score > best:
            best, best_text = score, cand
    if len(cand) >= 4 and cand in query:
        score = 0.5 + 0.4 * (len(cand) / len(query))
        if score > best:
            best, best_text = score, cand
    words = cand.split()
    if len(query) >= 2 and len(words) >= 2 and " " not in query \
            and query.isalpha():
        initials = "".join(w[0] for w in words if w)
        if query == initials and 0.85 > best:
            best, best_text = 0.85, cand
    return best, best_text


def _fuzzy_scores(query, scripts, recents):
    """[(effective, raw, script, best_text)] sorted by effective desc,
    for every script with raw >= FUZZY_SHOW. Effective = raw x
    (1 + log10(1 + runs)): recents reorder, they do not lower the
    acceptance bar."""
    normalized = _normalize(query)
    scored = []
    for script in scripts:
        texts = {script.get("name", ""),
                 " ".join(_stem_words(script.get("name", ""))),
                 script.get("description") or ""}
        texts.update(script.get("aliases") or [])
        texts.update(script.get("examples") or [])
        best, best_text = 0.0, ""
        for cand in texts:
            cand = _normalize(cand)
            if not cand:
                continue
            score, _ = _fuzzy_candidate_score(normalized, cand)
            if score > best:
                best, best_text = score, cand
        if best >= FUZZY_SHOW:
            runs = int((recents.get(script.get("id", "")) or {})
                       .get("runs") or 0)
            eff = best * (1.0 + math.log10(1 + runs))
            scored.append((eff, best, script, best_text))
    scored.sort(key=lambda s: (-s[0], s[2].get("id", "")))
    return scored


# ---------------------------------------------------------------- pure helpers
# Small functions the window and --self-test share, so the logic can
# be checked headless without creating a window.


def _snippet(stdout, stderr):
    """First non-empty line of stdout, else stderr, truncated to 28
    chars, or "(no output)". Same rule as widget.pyw."""
    for text in (stdout or "", stderr or ""):
        lines = text.strip().splitlines()
        if lines:
            return lines[0][:28]
    return "(no output)"


def _parse_ask_number(text, count):
    """The 1-based number typed in the ask box, or None when the text
    is not a number in range 1..count."""
    if not text.isdigit():
        return None
    n = int(text)
    if 1 <= n <= count:
        return n
    return None


def build_plan(script, why):
    """The typed plan shown in the confirmation dialog: exactly
    {script_id, name, why, mutating, args}. args is always empty --
    LLM text is only ever displayed as the "why", never a command
    line; a run executes only the allowlisted script id."""
    return {
        "script_id": script.get("id", ""),
        "name": script.get("name", script.get("id", "")),
        "why": why,
        "mutating": script.get("risk") != "read-only",
        "args": [],
    }


def _confirm_expired(created, now=None, timeout=CONFIRM_TIMEOUT):
    """True when a pending confirmation created at `created`
    (time.monotonic) is past its timeout. The server expires pendings
    60 s after creation; the widget treats an expired answer the
    same way (nothing runs)."""
    if now is None:
        now = time.monotonic()
    return now - created > timeout


def _run_all_should_stop(status, data):
    """Run-all stops on the first non-OK step: status != 200 or `ok`
    is not True."""
    return not (status == 200 and isinstance(data, dict)
                and data.get("ok") is True)


# ---------------------------------------------------------------- API client
class Api:
    """Thin HTTP client for the local server. The token lives only in
    memory on this instance; it is sent as a Bearer header, never in
    a URL, and never logged."""

    def __init__(self):
        self.token = None

    def request(self, method, path, body=None, token=None, timeout=5):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(SERVER + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw
        except Exception as exc:  # connection refused, timeout, ...
            return None, str(exc)


class _Signals(QObject):
    """One generic channel from worker threads to the GUI thread.
    Workers emit ("kind", ...) tuples; the window's _on_event slot
    dispatches them, so no widget is ever touched from a worker."""

    event = Signal(object)

# ---------------------------------------------------------------- Kip's face
# Kip's face is the 3D cartoon avatar: transparent PNGs in kip-3d/,
# one per expression, drawn into a small square in the header. The
# status dot is a separate small painted circle at the face's
# lower-right, driven by server state, not by expression. If a PNG
# fails to load, the old QPainter drawn face is used instead, so the
# widget never blanks or crashes.


FACE_DIR = os.path.join(HERE, "kip-3d")
FACE_FILES = {
    "idle": "kip-3d-idle.png",
    "thinking": "kip-3d-thinking.png",
    "focused": "kip-3d-focused.png",
    "happy": "kip-3d-happy.png",
    "concerned": "kip-3d-concerned.png",
}
FACE_SIZE = 48  # PNGs are drawn this tall (the widget is 60x48)


class KipFace(QWidget):
    """Kip's face (60x48 logical px) plus the server-status dot."""

    _EXPRESSIONS = ("idle", "thinking", "focused", "happy", "concerned")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(60, 48)
        self._expression = "idle"
        self._expr_gen = 0
        self._dot_color = QColor(THEME["error"])
        self._pixmaps = {}
        for name in self._EXPRESSIONS:
            self._pixmaps[name] = self._load_face(name)

    @staticmethod
    def _load_face(name):
        """Load one expression PNG, scaled to FACE_SIZE. Returns None
        when the file is missing or unreadable -- the caller falls
        back to the drawn face."""
        try:
            pix = QPixmap(os.path.join(FACE_DIR, FACE_FILES[name]))
            if pix.isNull():
                return None
            return pix.scaled(FACE_SIZE, FACE_SIZE,
                              Qt.KeepAspectRatio,
                              Qt.SmoothTransformation)
        except Exception:
            return None

    def sizeHint(self):
        from PySide6.QtCore import QSize
        return QSize(60, 48)

    def set_expression(self, name, revert_after_ms=None):
        """Change Kip's expression. idle (smile), thinking (eyes up,
        little "o" mouth, ...), focused (level gaze, flat mouth),
        happy (closed happy eyes, big smile), concerned (wide eyes,
        slanted brows, frown). With revert_after_ms, she returns to
        idle after that long unless another expression took over."""
        if name not in self._EXPRESSIONS:
            name = "idle"
        self._expression = name
        self._expr_gen += 1
        gen = self._expr_gen
        self.update()
        if revert_after_ms:
            QTimer.singleShot(revert_after_ms,
                              lambda gen=gen: self._revert(gen))

    def _revert(self, gen):
        if gen == self._expr_gen and self._expression != "idle":
            self.set_expression("idle")

    def set_dot(self, color):
        """Server-status dot color: green OK, amber running/thinking,
        red error/offline."""
        self._dot_color = QColor(color)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pix = self._pixmaps.get(self._expression)
        if pix is not None:
            x = (self.width() - pix.width()) // 2
            y = (self.height() - pix.height()) // 2
            painter.drawPixmap(x, y, pix)
        else:
            self._paint_drawn_face(painter)
        # Status dot at the face's lower-right.
        painter.setBrush(QBrush(self._dot_color))
        painter.setPen(QPen(QColor("white"), 1))
        painter.drawEllipse(46, 38, 10, 10)

    def _paint_drawn_face(self, painter):
        """Fallback: the original QPainter face, used only when the
        PNG for the current expression failed to load."""
        dark = QColor(THEME["face_dark"])
        name = self._expression
        pen_dark = QPen(dark, 2)
        # Tuft arc above the face.
        painter.setPen(pen_dark)
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(18, 0, 14, 10, 0, 180 * 16)
        # Face oval.
        painter.setBrush(QBrush(QColor(THEME["face"])))
        painter.setPen(QPen(QColor(THEME["face_outline"]), 2))
        painter.drawEllipse(5, 3, 42, 42)
        # Cheeks (slightly larger when happy).
        painter.setBrush(QBrush(QColor(THEME["cheek"])))
        painter.setPen(Qt.NoPen)
        if name == "happy":
            painter.drawEllipse(9, 25, 8, 6)
            painter.drawEllipse(35, 25, 8, 6)
        else:
            painter.drawEllipse(10, 26, 6, 5)
            painter.drawEllipse(36, 26, 6, 5)
        # Brows: raised when thinking/happy, level when focused,
        # slanted inward when concerned.
        brows = {
            "idle": ((14, 12, 22, 11), (32, 11, 40, 12)),
            "thinking": ((14, 10, 22, 9), (32, 9, 40, 10)),
            "focused": ((14, 13, 22, 13), (32, 13, 40, 13)),
            "happy": ((14, 10, 22, 9), (32, 9, 40, 10)),
            "concerned": ((14, 11, 22, 15), (32, 15, 40, 11)),
        }[name]
        painter.setPen(pen_dark)
        painter.drawLine(*brows[0])
        painter.drawLine(*brows[1])
        # Eyes: open ovals + glints by default; happy swaps in arcs.
        happy = name == "happy"
        painter.setPen(pen_dark)
        if happy:
            painter.setBrush(Qt.NoBrush)
            painter.drawArc(15, 17, 8, 8, 0, 180 * 16)
            painter.drawArc(31, 17, 8, 8, 0, 180 * 16)
        else:
            eye_l, eye_r = (15, 17, 23, 25), (31, 17, 39, 25)
            glint_l, glint_r = (17, 18, 19, 20), (33, 18, 35, 20)
            if name == "thinking":
                eye_l = (15, 15, 23, 23)
                eye_r = (31, 15, 39, 23)
                glint_l = (17, 16, 19, 18)
                glint_r = (33, 16, 35, 18)
            elif name == "focused":
                eye_l = (15, 18, 23, 26)
                eye_r = (31, 18, 39, 26)
                glint_l = (17, 19, 19, 21)
                glint_r = (33, 19, 35, 21)
            elif name == "concerned":
                eye_l = (14, 16, 24, 26)
                eye_r = (30, 16, 40, 26)
                glint_l = (16, 17, 18, 19)
                glint_r = (32, 17, 34, 19)
            painter.setBrush(QBrush(dark))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(*eye_l)
            painter.drawEllipse(*eye_r)
            painter.setBrush(QBrush(QColor("white")))
            painter.drawEllipse(*glint_l)
            painter.drawEllipse(*glint_r)
        # Mouth: smile (idle/happy), little "o" (thinking), flat
        # (focused), frown (concerned).
        painter.setPen(pen_dark)
        painter.setBrush(Qt.NoBrush)
        if name == "thinking":
            painter.drawEllipse(22, 29, 8, 8)
        elif name == "focused":
            painter.drawLine(20, 32, 32, 32)
        elif name == "happy":
            painter.drawArc(17, 26, 18, 12, 200 * 16, 140 * 16)
        elif name == "concerned":
            painter.drawArc(19, 27, 14, 10, 20 * 16, 140 * 16)
        else:
            painter.drawArc(19, 27, 14, 10, 200 * 16, 140 * 16)
        # Thinking dots, top-left of the canvas.
        if name == "thinking":
            painter.setPen(QPen(QColor(THEME["subtle_on_dark"]), 2))
            painter.setFont(QFont(THEME["font"], 10, QFont.Bold))
            painter.drawText(0, 11, "\u2026")
        # (Status dot is drawn by paintEvent, after the face.)


# ---------------------------------------------------------------- dialogs
class TokenDialog(QDialog):
    """Masked run-token entry. The token is kept in memory only."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Run token")
        self.setModal(True)
        layout = QVBoxLayout(self)
        label = QLabel("Enter the run token (kept in memory only, "
                       "forgotten when the widget closes):")
        label.setWordWrap(True)
        layout.addWidget(label)
        self._edit = QLineEdit(self)
        self._edit.setEchoMode(QLineEdit.Password)
        layout.addWidget(self._edit)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("plainButton")
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(cancel_btn)
        ok_btn = QPushButton("OK")
        ok_btn.setObjectName("accentButton")
        ok_btn.clicked.connect(self.accept)
        row.addWidget(ok_btn)
        layout.addLayout(row)
        self._edit.setFocus()

    def token(self):
        return self._edit.text().strip()


class PlanDialog(QDialog):
    """Confirmation as a typed plan: name, Why, Changes things,
    Arguments: none, plus Run / View / Cancel. Closing the dialog
    (X) counts as Cancel."""

    runRequested = Signal()
    viewRequested = Signal()
    cancelRequested = Signal()

    def __init__(self, parent, plan):
        super().__init__(parent)
        self.setWindowTitle("Run script?")
        self.setFixedSize(320, 250)
        self.setModal(True)
        layout = QVBoxLayout(self)
        name_label = QLabel(plan.get("name", plan.get("script_id", "")))
        name_label.setFont(QFont(THEME["font"], 11, QFont.Bold))
        name_label.setWordWrap(True)
        layout.addWidget(name_label)
        why_label = QLabel("Why: " + str(plan.get("why", "")))
        why_label.setWordWrap(True)
        layout.addWidget(why_label)
        if plan.get("mutating"):
            mut_text = ("Changes things: Yes \u2014 this script is "
                        "mutating.")
            mut_color = THEME["warn"]
        else:
            mut_text = ("Changes things: No \u2014 this script is "
                        "read-only.")
            mut_color = THEME["success"]
        mut_label = QLabel(mut_text)
        mut_label.setWordWrap(True)
        mut_label.setStyleSheet("color: %s;" % mut_color)
        layout.addWidget(mut_label)
        layout.addWidget(QLabel("Arguments: none"))
        note = QLabel("Only the script above will run.")
        note.setStyleSheet("color: %s;" % THEME["muted"])
        layout.addWidget(note)
        layout.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        view_btn = QPushButton("View")
        view_btn.setObjectName("plainButton")
        view_btn.clicked.connect(self.viewRequested.emit)
        row.addWidget(view_btn)
        run_btn = QPushButton("Run")
        run_btn.setObjectName("accentButton")
        run_btn.clicked.connect(self.runRequested.emit)
        row.addWidget(run_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("plainButton")
        cancel_btn.clicked.connect(self.cancelRequested.emit)
        row.addWidget(cancel_btn)
        layout.addLayout(row)

    def closeEvent(self, event):
        self.cancelRequested.emit()
        super().closeEvent(event)


class ScriptViewer(QDialog):
    """Read-only mono viewer for one script, with Run / Close.
    Closing returns focus to the plan dialog underneath."""

    runRequested = Signal()
    closeRequested = Signal()

    def __init__(self, parent, title, content):
        super().__init__(parent)
        self.setWindowTitle("View \u2014 " + title)
        self.resize(420, 360)
        self.setModal(True)
        layout = QVBoxLayout(self)
        text = QPlainTextEdit(self)
        text.setPlainText(content or "(could not load the script)")
        text.setReadOnly(True)
        text.setFont(QFont(THEME["font_mono"], 9))
        text.setObjectName("console")
        layout.addWidget(text, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        run_btn = QPushButton("Run this script")
        run_btn.setObjectName("accentButton")
        run_btn.clicked.connect(self.runRequested.emit)
        row.addWidget(run_btn)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("plainButton")
        close_btn.clicked.connect(self.closeRequested.emit)
        row.addWidget(close_btn)
        layout.addLayout(row)

    def closeEvent(self, event):
        self.closeRequested.emit()
        super().closeEvent(event)


class RunAllDialog(QDialog):
    """Run-all confirmation: lists exactly what will run, in list
    order, plus 'stops on the first error'. Yes proceeds, No cancels;
    no per-script popups follow."""

    def __init__(self, parent, scripts):
        super().__init__(parent)
        self.setWindowTitle("Run ALL scripts?")
        self.setModal(True)
        layout = QVBoxLayout(self)
        lines = ["%d. %s" % (i + 1, s.get("name", s.get("id", "")))
                 for i, s in enumerate(scripts)]
        label = QLabel("This runs every script in list order, one at "
                       "a time, and stops on the first error:\n\n"
                       + "\n".join(lines)
                       + "\n\nOnly proceed if you really mean all "
                         "of them.")
        label.setWordWrap(True)
        layout.addWidget(label)
        row = QHBoxLayout()
        row.addStretch(1)
        no_btn = QPushButton("No")
        no_btn.setObjectName("plainButton")
        no_btn.clicked.connect(self.reject)
        row.addWidget(no_btn)
        yes_btn = QPushButton("Yes")
        yes_btn.setObjectName("accentButton")
        yes_btn.clicked.connect(self.accept)
        row.addWidget(yes_btn)
        layout.addLayout(row)

    @staticmethod
    def confirm(parent, scripts):
        dlg = RunAllDialog(parent, scripts)
        return dlg.exec() == QDialog.Accepted


# ---------------------------------------------------------------- script row
class ScriptRow(QFrame):
    """One script row: star, number + name (bold), one-line
    description, state line, Run button. Clicking anywhere on the
    row (except star / Run) selects and runs it."""

    def __init__(self, window, script, number):
        super().__init__()
        self._window = window
        self._script = script
        self._sid = script.get("id", "")
        self.setObjectName("scriptRow")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(2)
        top = QHBoxLayout()
        pinned = window._is_pinned(self._sid)
        star_text = "\u2605" if pinned else "\u2606"
        star_color = THEME["star"] if pinned else THEME["star_off"]
        self.star = QPushButton(star_text)
        self.star.setFlat(True)
        self.star.setStyleSheet("background: transparent; border: none;"
                                " color: %s; font-size: 11pt;" % star_color)
        self.star.clicked.connect(
            lambda: window._on_pin_toggle(script))
        top.addWidget(self.star)
        name_label = QLabel("%d. %s" % (number, script.get("name",
                                                         self._sid)))
        name_label.setFont(QFont(THEME["font"], 10, QFont.Bold))
        name_label.setWordWrap(True)
        top.addWidget(name_label, 1)
        layout.addLayout(top)
        desc = QLabel(script.get("description") or "\u2014")
        desc.setWordWrap(True)
        desc.setStyleSheet("color: %s;" % THEME["muted"])
        layout.addWidget(desc)
        bottom = QHBoxLayout()
        self.state_label = QLabel(window._state_text(self._sid))
        self.state_label.setStyleSheet(
            "color: %s;" % window._state_color(self._sid))
        bottom.addWidget(self.state_label, 1)
        run_btn = QPushButton("Run")
        run_btn.setObjectName("accentButton")
        run_btn.clicked.connect(lambda: window._on_run(script))
        bottom.addWidget(run_btn)
        layout.addLayout(bottom)
        for child in self.findChildren(QWidget):
            child.installEventFilter(self)
        self.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonPress:
            if isinstance(obj, QPushButton):
                return False
            self._window._on_row_click(self._script)
            return True
        if event.type() == QEvent.Enter:
            self._window._row_hover_in(self._sid)
            return False
        if event.type() == QEvent.Leave:
            self._window._row_hover_leave(self._sid)
            return False
        return super().eventFilter(obj, event)

# ---------------------------------------------------------------- widget window
class WidgetWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.api = Api()
        self.signals = _Signals()
        self.signals.event.connect(self._on_event)
        self.scripts = []          # full list, scan order (numbers)
        self.displayed_scripts = []  # what the list shows right now
        self.recents = {}          # script id -> {runs, last_run, pinned}
        self.list_stale = False    # True while showing the cached list
        self.last_results = {}     # script id -> {ok, exit_code, snippet}
        self._running = set()      # script ids currently executing
        self._row_widgets = {}     # script id -> {row, state, star}
        self._filter_text = ""     # current live-filter text ("" = none)
        self._filter_top_raw = 0.0  # raw fuzzy of the top filtered row
        self.selected_idx = 0      # selection within displayed_scripts
        self._hover_sid = None     # script id under the pointer, or None
        self._plan_ctx = None      # active plan dialog context
        self._drag_offset = None
        self._server_up = False
        self._asking = False
        self._activity_polling = False
        self._last_activity_state = None

        self.setWindowFlags(Qt.FramelessWindowHint
                            | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowOpacity(0.95)
        self.resize(WIDTH, HEIGHT)
        self._build_ui()
        self._load_position()

        # Show the cached list immediately (marked stale) so the
        # widget is useful even before the server answers; then retry
        # the server in the background and refresh when it answers.
        cached = self._load_cache()
        if cached:
            self.scripts = cached
            self.list_stale = True
            self._recompute_display()
            self._set_status("Server offline \u2014 showing last-known "
                             "list.")
        else:
            self._recompute_display()
            self._set_status("Waiting for server\u2026")
        self._start_server_retry()
        self._activity_timer = QTimer(self)
        self._activity_timer.setInterval(2000)
        self._activity_timer.timeout.connect(self._poll_activity)
        self._activity_timer.start()
        self._tray = TrayManager(self)
        self._hotkeys = None
        if _is_windows():
            self._hotkeys = HotkeyThread(self)
            self._hotkeys.toggleRequested.connect(self._toggle)
            self._hotkeys.start()

    # -- UI construction ------------------------------------------------
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        main = QFrame(self)
        main.setObjectName("mainFrame")
        outer.addWidget(main)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 64))
        main.setGraphicsEffect(shadow)
        main_layout = QVBoxLayout(main)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Header (drag handle) -- Kip's face, name, menu, quit.
        header = QFrame(main)
        header.setObjectName("headerFrame")
        header.setFixedHeight(56)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(8, 4, 6, 4)
        self.face = KipFace(header)
        header_layout.addWidget(self.face)
        name_box = QVBoxLayout()
        title = QLabel("Kip")
        title.setObjectName("titleLabel")
        subtitle = QLabel("KeepTheScriptFlow")
        subtitle.setObjectName("subtitleLabel")
        name_box.addWidget(title)
        name_box.addWidget(subtitle)
        header_layout.addLayout(name_box, 1)
        menu_btn = QPushButton("\u2630")
        menu_btn.setObjectName("headerButton")
        menu_btn.clicked.connect(self._show_menu)
        header_layout.addWidget(menu_btn)
        hide_btn = QPushButton("\u00d7")
        hide_btn.setObjectName("headerButton")
        hide_btn.clicked.connect(self._hide)
        header_layout.addWidget(hide_btn)
        main_layout.addWidget(header)
        self._drag_widgets = [header, self.face, title, subtitle]
        for widget in self._drag_widgets:
            widget.installEventFilter(self)

        # Content: ask bubble, list, output console, footer.
        content = QFrame(main)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(8, 8, 8, 8)
        content_layout.setSpacing(6)
        bubble = QFrame(content)
        bubble.setObjectName("bubbleFrame")
        bubble_layout = QVBoxLayout(bubble)
        bubble_layout.setContentsMargins(6, 6, 6, 6)
        bubble_layout.setSpacing(4)
        ask_row = QHBoxLayout()
        self.ask_entry = QLineEdit(bubble)
        self.ask_entry.setObjectName("askEntry")
        self.ask_entry.setPlaceholderText(ASK_HINT)
        self.ask_entry.returnPressed.connect(self._on_ask)
        self.ask_entry.textChanged.connect(self._apply_filter)
        self.ask_entry.installEventFilter(self)
        ask_row.addWidget(self.ask_entry, 1)
        ask_btn = QPushButton("Ask")
        ask_btn.setObjectName("accentButton")
        ask_btn.clicked.connect(self._on_ask)
        ask_row.addWidget(ask_btn)
        bubble_layout.addLayout(ask_row)
        self.answer_label = QLabel("")
        self.answer_label.setObjectName("answerLabel")
        self.answer_label.setWordWrap(True)
        bubble_layout.addWidget(self.answer_label)
        content_layout.addWidget(bubble)

        self.list_label = QLabel("Scripts \u2014 click a row to run it")
        content_layout.addWidget(self.list_label)
        self.scroll = QScrollArea(content)
        self.scroll.setObjectName("listScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows_host = QWidget(self.scroll)
        self.rows_layout = QVBoxLayout(self.rows_host)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(3)
        self.scroll.setWidget(self.rows_host)
        content_layout.addWidget(self.scroll, 1)

        content_layout.addWidget(QLabel("Output"))
        self.output = QPlainTextEdit(content)
        self.output.setObjectName("console")
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(200)
        self.output.setFixedHeight(110)
        content_layout.addWidget(self.output)

        footer = QHBoxLayout()
        self.status_label = QLabel("Starting\u2026")
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)
        forget_btn = QPushButton("Forget token")
        forget_btn.setObjectName("plainButton")
        forget_btn.clicked.connect(self._forget_token)
        footer.addWidget(forget_btn)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.setObjectName("plainButton")
        refresh_btn.clicked.connect(self._refresh_list)
        footer.addWidget(refresh_btn)
        content_layout.addLayout(footer)
        main_layout.addWidget(content, 1)

    # -- event filter (header drag + ask-box arrows) --------------------
    def eventFilter(self, obj, event):
        if obj is self.ask_entry and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Up:
                self._on_arrow(-1)
                return True
            if event.key() == Qt.Key_Down:
                self._on_arrow(1)
                return True
            return False
        if obj in self._drag_widgets:
            if event.type() == QEvent.MouseButtonPress:
                self._drag_offset = (event.globalPosition().toPoint()
                                     - self.pos())
                return True
            if event.type() == QEvent.MouseMove:
                if self._drag_offset is not None:
                    self.move(event.globalPosition().toPoint()
                              - self._drag_offset)
                return True
            if event.type() == QEvent.MouseButtonRelease:
                self._drag_offset = None
                self._save_position()
                return True
        return super().eventFilter(obj, event)

    # -- keyboard --------------------------------------------------------
    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Up:
            self._on_arrow(-1)
            return
        if key == Qt.Key_Down:
            self._on_arrow(1)
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            focus = QApplication.focusWidget()
            if focus is self.ask_entry \
                    or isinstance(focus, QPushButton) \
                    or self._plan_ctx is not None:
                return
            self._run_selected()
            return
        if Qt.Key_1 <= key <= Qt.Key_9:
            if QApplication.focusWidget() is self.ask_entry:
                return
            self._on_digit_key(key - Qt.Key_0)
            return
        super().keyPressEvent(event)

    # -- position --------------------------------------------------------
    def _screen_bounds(self):
        """(x, y, width, height) of the primary screen, or a fallback."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return (0, 0, 1024, 768)
        geom = screen.availableGeometry()
        return (geom.x(), geom.y(), geom.width(), geom.height())

    def _load_position(self):
        x, y = None, None
        try:
            with open(POSITION_FILE, encoding="utf-8") as f:
                pos = json.load(f)
            x, y = int(pos["x"]), int(pos["y"])
        except (OSError, ValueError, KeyError, TypeError):
            x, y = None, None
        sx, sy, sw, sh = self._screen_bounds()
        if x is None:
            # Default: top-right of the primary screen.
            x = max(0, sx + sw - WIDTH - 20)
            y = 60
        x = max(sx, min(x, sx + sw - 80))
        y = max(sy, min(y, sy + sh - 80))
        self.move(x, y)

    def _save_position(self):
        try:
            with open(POSITION_FILE, "w", encoding="utf-8") as f:
                json.dump({"x": self.x(), "y": self.y()}, f)
        except OSError:
            pass

    # -- menu / hide / quit ----------------------------------------------
    def _show_menu(self):
        menu = QMenu(self)
        hide_action = QAction("Hide (tray icon or Ctrl+Alt+K to show)",
                              self)
        hide_action.triggered.connect(self._hide)
        menu.addAction(hide_action)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)
        menu.exec(QCursor.pos())

    def _hide(self):
        self.hide()

    def closeEvent(self, event):
        # X / Alt+F4 hides to the tray instead of quitting; Quit
        # lives in the menu and the tray right-click menu.
        event.ignore()
        self.hide()

    def _show(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self.ask_entry.setFocus()

    def _toggle(self):
        if self.isHidden():
            self._show()
        else:
            self._hide()

    def _quit(self):
        self._save_position()
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys.wait(2000)
        self._tray.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # -- status / output --------------------------------------------------
    def _set_status(self, text):
        self.status_label.setText(text)

    def _set_dot(self, color):
        self.face.set_dot(color)

    def _set_expression(self, name, revert_after_ms=None):
        self.face.set_expression(name, revert_after_ms)

    def _append_output(self, text):
        self.output.appendPlainText(text.rstrip())
        bar = self.output.verticalScrollBar()
        bar.setValue(bar.maximum())

    # -- token -------------------------------------------------------------
    def _ensure_token(self):
        """Prompt once (masked) when no token is held. Returns the
        token, or None when the user cancels. Memory only."""
        if self.api.token:
            return self.api.token
        dlg = TokenDialog(self)
        if dlg.exec() == QDialog.Accepted and dlg.token():
            self.api.token = dlg.token()
            return self.api.token
        return None

    def _forget_token(self):
        self.api.token = None
        self._set_status("Run token forgotten \u2014 you will be asked "
                         "again.")

    def _token_rejected(self):
        self.api.token = None
        self._set_dot(THEME["error"])
        self._set_expression("concerned")
        self._set_status("Token rejected \u2014 check the server token "
                         "and retry.")

    # -- script list (the primary, failure-proof path) ---------------------
    def _load_cache(self):
        """Last-known script list, or []. The cache holds script
        metadata only -- never the token."""
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            scripts = data.get("scripts") or []
            return scripts if isinstance(scripts, list) else []
        except (OSError, ValueError):
            return []

    def _save_cache(self):
        try:
            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump({"saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "scripts": self.scripts}, f)
        except OSError:
            pass

    def _fetch_all(self):
        """One (scripts, recents) fetch from the public endpoints.
        Puts the results on the signal channel; returns True on
        success."""
        status, data = self.api.request("GET", "/api/scripts")
        if status == 200 and isinstance(data, dict):
            self.signals.event.emit(("scripts", data.get("scripts") or []))
            status2, data2 = self.api.request("GET", "/api/recents")
            if status2 == 200 and isinstance(data2, dict):
                self.signals.event.emit(
                    ("recents", data2.get("recents") or {}))
            return True
        return False

    def _start_server_retry(self):
        """Retry the fetch in the background for ~30 s (the server may
        still be starting at logon). The first success replaces the
        cached list and clears the stale note."""

        def _retry():
            deadline = time.monotonic() + SERVER_RETRY_SECONDS
            while time.monotonic() < deadline:
                if self._fetch_all():
                    return
                time.sleep(SERVER_RETRY_INTERVAL)
            self.signals.event.emit(("server_down", None))

        threading.Thread(target=_retry, daemon=True).start()

    def _refresh_list(self):
        """Manual refresh: same public endpoints, no token needed."""
        self._set_status("Refreshing list\u2026")

        def _fetch():
            if not self._fetch_all():
                self.signals.event.emit(("server_down", None))

        threading.Thread(target=_fetch, daemon=True).start()

    def _poll_activity(self):
        """Poll GET /api/activity (public, read-only) every 2 s so
        Kip's face/status follow what the server is doing while the
        widget itself is idle."""
        if self._activity_polling:
            return
        self._activity_polling = True

        def _poll():
            status, data = self.api.request("GET", "/api/activity",
                                            timeout=5)
            try:
                if status == 200 and isinstance(data, dict):
                    self.signals.event.emit(("activity", data))
                else:
                    self.signals.event.emit(("activity", None))
            except RuntimeError:
                # Window closed while the poll was in flight; the
                # signal source is gone, so there is nothing to update.
                pass
            finally:
                self._activity_polling = False

        threading.Thread(target=_poll, daemon=True).start()

    def _number_of(self, script_id):
        """Stable 1-based number of a script in the full (scan-order)
        list, or None. Numbers never change when pins reorder the
        display, so typing a number always runs the same script."""
        for i, s in enumerate(self.scripts):
            if s.get("id") == script_id:
                return i + 1
        return None

    def _name_of(self, sid):
        for s in self.scripts:
            if s.get("id") == sid:
                return s.get("name", sid)
        return sid

    def _is_pinned(self, script_id):
        return bool((self.recents.get(script_id) or {}).get("pinned"))

    def _recompute_display(self):
        """Rebuild displayed_scripts from the full list + the live
        filter + pins, then render. No filter: pinned first (scan
        order within each group). Filter: fuzzy score >= FUZZY_SHOW,
        ranked by fuzzy x (1 + log10(1 + runs))."""
        if self._filter_text:
            scored = _fuzzy_scores(self._filter_text, self.scripts,
                                   self.recents)
            self.displayed_scripts = [s for _e, _r, s, _t in scored]
            self._filter_top_raw = scored[0][1] if scored else 0.0
            n = len(self.displayed_scripts)
            if n:
                self.list_label.setText(
                    "%d match(es) \u2014 Enter runs the top one" % n)
            else:
                self.list_label.setText("No matches \u2014 Enter asks "
                                        "the router")
        else:
            self._filter_top_raw = 0.0
            pinned = [s for s in self.scripts
                      if self._is_pinned(s.get("id", ""))]
            rest = [s for s in self.scripts
                    if not self._is_pinned(s.get("id", ""))]
            self.displayed_scripts = pinned + rest
            self.list_label.setText("Scripts \u2014 click a row to run it")
        self.selected_idx = 0
        self._render_list()

    def _render_list(self):
        while self.rows_layout.count():
            item = self.rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._row_widgets = {}
        self._hover_sid = None
        if not self.displayed_scripts:
            if self._server_up:
                text = "No scripts found."
            else:
                text = ("No scripts cached yet \u2014 start the server.")
            label = QLabel(text)
            label.setWordWrap(True)
            self.rows_layout.addWidget(label)
            self.rows_layout.addStretch(1)
            return
        for script in self.displayed_scripts:
            self._render_row(script)
        self.rows_layout.addStretch(1)
        self._update_selection()

    def _render_row(self, script):
        sid = script.get("id", "")
        number = self._number_of(sid)
        script["_number"] = number
        row = ScriptRow(self, script, number)
        self.rows_layout.addWidget(row)
        self._row_widgets[sid] = {"row": row, "state": row.state_label,
                                  "star": row.star}

    def _on_row_click(self, script):
        self._select_row(script.get("id", ""))
        self._on_run(script)

    # -- selection + keyboard ----------------------------------------------
    def _select_row(self, script_id):
        for i, s in enumerate(self.displayed_scripts):
            if s.get("id") == script_id:
                self.selected_idx = i
                self._update_selection()
                return

    def _paint_row(self, sid, bg):
        """Set one row's background. Used by selection and hover so
        the two never fight."""
        widgets = self._row_widgets.get(sid)
        if widgets is None:
            return
        widgets["row"].setStyleSheet(
            "QFrame#scriptRow { background-color: %s; border: 1px solid "
            "%s; border-radius: 8px; }" % (bg, THEME["card_border"]))

    def _row_hover_in(self, script_id):
        if script_id == self._hover_sid:
            return
        if self._hover_sid is not None:
            self._row_hover_out(self._hover_sid)
        self._hover_sid = script_id
        if self.displayed_scripts \
                and self.displayed_scripts[self.selected_idx].get("id") \
                != script_id:
            self._paint_row(script_id, THEME["row_hover"])

    def _row_hover_out(self, sid):
        if self._hover_sid == sid:
            self._hover_sid = None
        if not self.displayed_scripts:
            return
        selected = self.displayed_scripts[self.selected_idx].get("id") \
            if self.displayed_scripts else None
        self._paint_row(sid, SELECT_BG if sid == selected else ROW_BG)

    def _row_hover_leave(self, sid):
        """Leave guard: ignore the event when the pointer just moved
        to another widget inside the same row, so the hover tint does
        not flicker."""
        under = QApplication.widgetAt(QCursor.pos())
        widgets = self._row_widgets.get(sid)
        cur = under
        while cur is not None and widgets is not None:
            if cur is widgets["row"]:
                return
            cur = cur.parentWidget()
        self._row_hover_out(sid)

    def _update_selection(self):
        """Highlight the selected row and scroll it into view."""
        for i, script in enumerate(self.displayed_scripts):
            sid = script.get("id", "")
            if i == self.selected_idx:
                self._paint_row(sid, SELECT_BG)
            elif sid == self._hover_sid:
                self._paint_row(sid, THEME["row_hover"])
            else:
                self._paint_row(sid, ROW_BG)
        if not self.displayed_scripts:
            return
        script = self.displayed_scripts[self.selected_idx]
        widgets = self._row_widgets.get(script.get("id", ""))
        if widgets is not None:
            self.scroll.ensureWidgetVisible(widgets["row"])

    def _on_arrow(self, delta):
        """Up/Down move the selection. Works from the ask box too --
        arrows never edit entry text, so there is no conflict."""
        if not self.displayed_scripts:
            return
        n = len(self.displayed_scripts)
        self.selected_idx = (self.selected_idx + delta) % n
        self._update_selection()

    def _run_selected(self):
        if not self.displayed_scripts:
            return
        script = self.displayed_scripts[self.selected_idx]
        self._on_run(script)

    def _on_digit_key(self, n):
        """Number keys 1-9 run that row (by stable full-list number),
        when the key was not typed into the ask box. A number that is
        not in the current view does nothing."""
        if QApplication.focusWidget() is self.ask_entry:
            return
        for script in self.displayed_scripts:
            if script.get("_number") == n:
                self._select_row(script.get("id", ""))
                self._on_run(script)
                return
        self._set_status("No row %d in the current view." % n)

    # -- run tracking -------------------------------------------------------
    def _state_text(self, sid):
        """What a row shows: running..., the last result (check/cross +
        exit code + short output snippet) until the next action, else
        idle."""
        if sid in self._running:
            return "running\u2026"
        res = self.last_results.get(sid)
        if res:
            mark = "\u2713" if res["ok"] else "\u2717"
            return "%s %s \u00b7 %s" % (mark, res["exit_code"],
                                        res["snippet"])
        return "idle"

    def _state_color(self, sid):
        """Run-state colors: amber while running, green on success,
        red on failure, muted when idle."""
        if sid in self._running:
            return THEME["warn"]
        if sid in self.last_results:
            return THEME["success"] if self.last_results[sid]["ok"] \
                else THEME["error"]
        return THEME["muted"]

    def _refresh_row_state(self, sid):
        widgets = self._row_widgets.get(sid)
        if widgets is not None:
            widgets["state"].setText(self._state_text(sid))
            widgets["state"].setStyleSheet(
                "color: %s;" % self._state_color(sid))

    def _set_running(self, sid):
        self._running.add(sid)
        self._set_expression("focused")
        self._refresh_row_state(sid)

    def _set_result(self, sid, ok, exit_code, stdout, stderr):
        self._running.discard(sid)
        self.last_results[sid] = {"ok": bool(ok), "exit_code": exit_code,
                                  "snippet": _snippet(stdout, stderr)}
        self._refresh_row_state(sid)

    def _clear_running(self, sid):
        """A run that never happened (cancelled, 401): stop showing
        "running..." but keep the last real result."""
        self._running.discard(sid)
        self._refresh_row_state(sid)

    # -- favourites ----------------------------------------------------------
    def _on_pin_toggle(self, script):
        """Star toggle: pin/unpin through POST /api/pin (token-gated).
        The list re-renders with pinned rows on top."""
        sid = script.get("id", "")
        token = self._ensure_token()
        if not token:
            self._set_status("Pin cancelled \u2014 no token entered.")
            return
        pinned = not self._is_pinned(sid)

        def _pin():
            status, data = self.api.request(
                "POST", "/api/pin",
                {"script_id": sid, "pinned": pinned}, token=token,
                timeout=10)
            self.signals.event.emit(("pin_result", sid, pinned, status,
                                     data))

        threading.Thread(target=_pin, daemon=True).start()

    # -- live filter ----------------------------------------------------------
    def _apply_filter(self):
        """Live-filter the visible list as the user types. Numbers,
        "all", empty text, and the hint show the full list; anything
        else filters by fuzzy score, ranked by fuzzy x recents."""
        text = self.ask_entry.text().strip()
        if not text or text == ASK_HINT or text.isdigit() \
                or text.lower() == "all":
            if self._filter_text:
                self._filter_text = ""
                self._recompute_display()
            return
        if text == self._filter_text:
            return
        self._filter_text = text
        self._recompute_display()

    # -- running a script from the list -------------------------------------
    def _on_run(self, script):
        """Row click / Run button / keyboard: direct run through
        POST /api/run. Mutating scripts get the typed-plan dialog
        first. This path uses only the list + run endpoints -- never
        the router, embeddings, or a model."""
        sid = script.get("id", "")
        name = script.get("name", sid)
        if script.get("risk") != "read-only":
            plan = build_plan(script, "Selected from the script list")
            self._show_plan_dialog(
                plan,
                lambda: self._run_now(script),
                lambda: self._set_status("Run cancelled: %s" % name))
            return
        self._run_now(script)

    def _run_now(self, script):
        sid = script.get("id", "")
        name = script.get("name", sid)
        token = self._ensure_token()
        if not token:
            self._set_status("Run cancelled \u2014 no token entered.")
            return
        self._set_running(sid)
        self._set_dot(THEME["warn"])
        self._set_status("Running %s\u2026" % name)

        def _run():
            status, data = self.api.request(
                "POST", "/api/run", {"name": sid}, token=token,
                timeout=RUN_TIMEOUT)
            self.signals.event.emit(("run_result", sid, status, data))

        threading.Thread(target=_run, daemon=True).start()

    # -- ask box (convenience on top of the list) ---------------------------
    def _on_ask(self):
        text = self.ask_entry.text().strip()
        if not text or text == ASK_HINT:
            return
        # Numbered-list shortcuts, before the router: a number runs
        # that script, "all" runs every script in list order. Both use
        # the list path directly -- no router, no model.
        n = _parse_ask_number(text, len(self.scripts))
        if text.isdigit():
            if n is not None:
                script = self.scripts[n - 1]
                self.answer_label.setText(
                    "Running %d. %s\u2026" % (n, script.get("name", "")))
                self._on_run(script)
            else:
                self.answer_label.setText(
                    "No script %s \u2014 the list has %d script(s)."
                    % (text, len(self.scripts)))
            return
        if text.lower() == "all":
            self._on_run_all()
            return
        # Live filter has a good top match: run it directly (this is
        # the fuzzy step, zero model cost). Otherwise ask the server
        # router (keyword -> fuzzy -> embeddings -> LLM).
        if self._filter_text and self.displayed_scripts \
                and self._filter_top_raw >= FUZZY_ACCEPT:
            script = self.displayed_scripts[self.selected_idx]
            self.answer_label.setText(
                "Running %s (fuzzy %.2f)\u2026"
                % (script.get("name", ""), self._filter_top_raw))
            self._on_run(script)
            return
        token = self._ensure_token()
        if not token:
            self._set_status("Ask cancelled \u2014 no token entered.")
            return
        self.answer_label.setText("Thinking\u2026")
        self._set_dot(THEME["warn"])
        self._set_expression("thinking")
        self._asking = True

        def _ask():
            status, data = self.api.request(
                "POST", "/api/ask", {"text": text}, token=token,
                timeout=ASK_TIMEOUT)
            self.signals.event.emit(("ask_result", status, data))

        threading.Thread(target=_ask, daemon=True).start()

    def _on_run_all(self):
        """Run every script in list order, one at a time, logging each.
        Running everything is a big mutating action, so one
        confirmation first lists exactly what will run. The batch
        stops on the first error -- a failed script means the rest do
        not run."""
        if not self.scripts:
            self.answer_label.setText("No scripts to run.")
            return
        token = self._ensure_token()
        if not token:
            self._set_status("Run cancelled \u2014 no token entered.")
            return
        if not RunAllDialog.confirm(self, self.scripts):
            self._set_status("Run-all cancelled.")
            return
        self.answer_label.setText(
            "Running all %d scripts, one at a time\u2026"
            % len(self.scripts))
        self._set_status("Running all scripts\u2026")
        scripts = list(self.scripts)

        def _run_all():
            for i, script in enumerate(scripts):
                sid = script.get("id", "")
                status, data = self.api.request(
                    "POST", "/api/run", {"name": sid}, token=token,
                    timeout=RUN_TIMEOUT)
                self.signals.event.emit(("run_result", sid, status, data))
                if _run_all_should_stop(status, data):
                    self.signals.event.emit(
                        ("run_all_done", i + 1, len(scripts), True,
                         script.get("name", sid)))
                    return
                time.sleep(0.5)
            self.signals.event.emit(("run_all_done", len(scripts),
                                     len(scripts), False, ""))

        threading.Thread(target=_run_all, daemon=True).start()

    # -- typed-plan confirmation ---------------------------------------------
    def _show_plan_dialog(self, plan, on_yes, on_no):
        """Confirmation as a typed plan: the dialog shows exactly
        {script_id, name, why, mutating, args} plus a View option.
        The plan's "why" is text to display only, and args is always
        empty -- LLM text never becomes a command line; the run
        executes only plan["script_id"] through the allowlisted run
        endpoint."""
        dlg = PlanDialog(self, plan)
        dlg.runRequested.connect(lambda: self._plan_accept(on_yes))
        dlg.viewRequested.connect(lambda: self._plan_view(plan))
        dlg.cancelRequested.connect(lambda: self._plan_cancel(on_no))
        self._plan_ctx = {"plan": plan, "on_yes": on_yes, "on_no": on_no,
                          "dialog": dlg}
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _plan_accept(self, on_yes):
        ctx = self._plan_ctx
        self._plan_ctx = None
        if ctx is not None:
            ctx["dialog"].deleteLater()
        on_yes()

    def _plan_cancel(self, on_no):
        ctx = self._plan_ctx
        self._plan_ctx = None
        if ctx is not None:
            ctx["dialog"].deleteLater()
        on_no()

    def _plan_view(self, plan):
        """Fetch the script content (public GET) and show it read-only
        in a viewer with Run / Close. The viewer sits on top of the
        plan dialog while it is open."""
        ctx = self._plan_ctx
        if ctx is None:
            return

        def _fetch():
            status, data = self.api.request(
                "GET", "/api/script?name=" + urllib.parse.quote(
                    plan.get("script_id", ""), safe=""), timeout=10)
            content = ""
            if status == 200 and isinstance(data, dict):
                content = data.get("content", "")
            elif isinstance(data, str):
                content = data
            self.signals.event.emit(("script_content", content))

        threading.Thread(target=_fetch, daemon=True).start()

    def _open_script_viewer(self, content):
        ctx = self._plan_ctx
        if ctx is None:
            return
        plan = ctx["plan"]
        viewer = ScriptViewer(self, plan.get("name", ""),
                              content)
        viewer.runRequested.connect(lambda: self._viewer_run(viewer))
        viewer.closeRequested.connect(
            lambda: self._viewer_close(viewer))
        ctx["viewer"] = viewer
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()

    def _viewer_close(self, viewer):
        ctx = self._plan_ctx
        viewer.deleteLater()
        if ctx is not None:
            ctx.pop("viewer", None)
            if ctx["dialog"] is not None:
                ctx["dialog"].raise_()
                ctx["dialog"].activateWindow()

    def _viewer_run(self, viewer):
        ctx = self._plan_ctx
        viewer.deleteLater()
        if ctx is None:
            return
        on_yes = ctx["on_yes"]
        self._plan_ctx = None
        ctx["dialog"].deleteLater()
        on_yes()

    def _confirm_pending(self, plan, run_id):
        """Confirmation for a mutating script the router picked: show
        the server's typed plan, then POST /api/confirm either way so
        the server logs it."""
        self._show_plan_dialog(
            plan,
            lambda: self._confirm_answer(run_id, True),
            lambda: self._confirm_answer(run_id, False))

    def _confirm_answer(self, run_id, yes):
        token = self.api.token
        if not token:
            self.answer_label.setText("Token missing \u2014 ask again.")
            return
        self._set_status("Confirming\u2026")

        def _confirm():
            status, data = self.api.request(
                "POST", "/api/confirm", {"run_id": run_id, "yes": yes},
                token=token, timeout=RUN_TIMEOUT)
            self.signals.event.emit(("confirm_result", status, data))

        threading.Thread(target=_confirm, daemon=True).start()

    # -- event dispatch (runs on the GUI thread) ------------------------------
    def _on_event(self, event):
        kind = event[0]
        if kind == "scripts":
            self.scripts = event[1]
            self.list_stale = False
            self._server_up = True
            self._set_dot(THEME["success"])
            self._set_expression("idle")
            self._set_status(
                "Server OK \u2014 %d script(s)." % len(self.scripts))
            self._save_cache()
            self._recompute_display()
        elif kind == "recents":
            self.recents = event[1] if isinstance(event[1], dict) else {}
            self._recompute_display()
        elif kind == "server_down":
            self._server_up = False
            self._set_dot(THEME["error"])
            self._set_expression("concerned")
            if self.scripts:
                self.list_stale = True
                self._set_status("Server offline \u2014 showing "
                                 "last-known list (stale).")
            else:
                self._set_status("Server not running \u2014 start "
                                 "KeepTheScriptFlow.")
            self._recompute_display()
        elif kind == "run_result":
            _k, sid, status, data = event
            self._handle_run_result(sid, status, data)
        elif kind == "ask_result":
            _k, status, data = event
            self._handle_ask_result(status, data)
        elif kind == "confirm_result":
            _k, status, data = event
            sid = (data or {}).get("script_id", "") \
                if isinstance(data, dict) else ""
            self._handle_run_result(sid, status, data)
        elif kind == "pin_result":
            _k, sid, pinned, status, data = event
            if status == 200:
                entry = self.recents.get(sid) or {}
                entry["pinned"] = pinned
                self.recents[sid] = entry
                self._recompute_display()
                self._set_status(
                    "%s %s." % ("Pinned" if pinned else "Unpinned",
                                self._name_of(sid)))
            elif status == 401:
                self._token_rejected()
            else:
                self._set_status("Pin failed \u2014 server error.")
        elif kind == "script_content":
            self._open_script_viewer(event[1])
        elif kind == "run_all_done":
            _k, done, total, stopped, failed_name = event
            self._set_dot(THEME["success"] if self._server_up
                          else THEME["error"])
            if stopped:
                self._set_status(
                    "Stopped after %d of %d \u2014 %s failed."
                    % (done, total, failed_name))
                self.answer_label.setText(
                    "Stopped on %s \u2014 the rest did not run."
                    % failed_name)
                self._set_expression("concerned", revert_after_ms=4000)
            else:
                self._set_status(
                    "Finished running all %d script(s)." % total)
                self.answer_label.setText(
                    "Ran all %d scripts \u2014 see the list and output "
                    "for each result." % total)
                self._set_expression("happy", revert_after_ms=4000)
        elif kind == "token_rejected":
            self._token_rejected()
        elif kind == "activity":
            self._handle_activity(event[1])

    def _handle_activity(self, data):
        """Drive Kip's face/status from GET /api/activity while the
        widget itself is idle. Local run/ask state still wins while a
        run is in flight, and a pending plan dialog owns the face."""
        if data is None:
            return
        if self._running or self._asking or self._plan_ctx is not None:
            return
        state = data.get("state")
        if state == self._last_activity_state:
            return
        self._last_activity_state = state
        detail = data.get("detail") or ""
        if state == "idle":
            self._set_expression("idle")
            self._set_dot(THEME["success"])
            self._set_status(detail or "Server OK.")
        elif state == "thinking":
            self._set_expression("thinking")
            self._set_dot(THEME["warn"])
            self._set_status(detail or "Thinking\u2026")
        elif state == "running":
            self._set_expression("focused")
            self._set_dot(THEME["warn"])
            self._set_status(detail or "Running\u2026")
        elif state == "waiting":
            self._set_expression("thinking")
            self._set_dot(THEME["warn"])
            self._set_status(detail or "Waiting on you.")
        elif state == "done":
            self._set_expression("happy", revert_after_ms=4000)
            self._set_dot(THEME["success"])
            self._set_status(detail or "Done.")
        elif state == "error":
            self._set_expression("concerned", revert_after_ms=4000)
            self._set_dot(THEME["error"])
            self._set_status(detail or "Error.")

    def _handle_run_result(self, sid, status, data):
        self._set_dot(THEME["success"] if self._server_up
                      else THEME["error"])
        if status is None:
            self._clear_running(sid)
            self._set_status("Server not reachable.")
            self._append_output("Could not reach the server: %s" % data)
            return
        if status == 401:
            self._token_rejected()
            self._clear_running(sid)
            return
        if not isinstance(data, dict):
            self._clear_running(sid)
            self._set_status("Unexpected server reply.")
            return
        if data.get("cancelled"):
            self._clear_running(sid)
            self._set_status("Run cancelled.")
            return
        run = data.get("run") or data
        ok = run.get("ok")
        exit_code = run.get("exit_code")
        elapsed = run.get("elapsed_s")
        self._set_result(sid, ok, exit_code, run.get("stdout") or "",
                         run.get("stderr") or "")
        if ok:
            self._set_status("Done \u2014 exit %s in %s s."
                             % (exit_code, elapsed))
            self._set_expression("happy", revert_after_ms=4000)
        else:
            self._set_status("Failed \u2014 exit %s in %s s."
                             % (exit_code, elapsed))
            self._set_expression("concerned", revert_after_ms=4000)
        out = run.get("stdout") or ""
        err = run.get("stderr") or ""
        text = out if out else "(no stdout)"
        if err:
            text += "\n--- stderr ---\n" + err
        self._append_output(text)

    def _handle_ask_result(self, status, data):
        self._asking = False
        self._set_dot(THEME["success"] if self._server_up
                      else THEME["error"])
        if status is None:
            self.answer_label.setText("Server not reachable.")
            self._set_status("Server not reachable.")
            self._set_expression("concerned")
            return
        if status == 401:
            self._token_rejected()
            self.answer_label.setText("")
            return
        if not isinstance(data, dict):
            self.answer_label.setText("Unexpected server reply.")
            return
        if not data.get("matched"):
            # Clarification path: point at the numbered list, so the
            # user can just type a number instead of rewording.
            cands = data.get("candidates") or []
            n = len(self.scripts)
            if cands:
                parts = []
                for c in cands:
                    num = self._number_of(c.get("script_id", ""))
                    name = c.get("script_id", "").split("/")[-1]
                    parts.append("%s. %s" % (num, name) if num else name)
                self.answer_label.setText(
                    "%s Type the number to run it: %s"
                    % (data.get("reply", ""), " or ".join(parts)))
            else:
                self.answer_label.setText(
                    "%s Type a script number (1\u2013%d) from the list "
                    "below, or reword it." % (data.get("reply", ""), n))
            self._set_status("No script matched.")
            self._set_expression("idle")
            return
        script_id = data.get("script_id", "")
        if data.get("pending"):
            # Mutating script: confirm with the server's typed plan.
            plan = data.get("plan") or {
                "script_id": script_id,
                "name": data.get("name", script_id),
                "why": data.get("reply", ""),
                "mutating": True, "args": []}
            self._confirm_pending(plan, data.get("run_id", ""))
            return
        run = data.get("run") or {}
        self._handle_run_result(script_id, status,
                                {"run": run, "ok": run.get("ok")})
        self.answer_label.setText(data.get("reply", ""))

# ---------------------------------------------------------------- tray + hotkeys
class TrayManager:
    """QSystemTrayIcon with kip.ico. Left-click (or double-click)
    toggles show/hide; right-click opens Show/Hide + Quit. Inert
    when no tray is available (e.g. headless Linux) or kip.ico is
    missing."""

    def __init__(self, window):
        self._window = window
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if not os.path.exists(TRAY_ICON_FILE):
            return
        self.tray = QSystemTrayIcon(QIcon(TRAY_ICON_FILE), window)
        self.tray.setToolTip("Kip - KeepTheScriptFlow")
        menu = QMenu(window)
        self._toggle_action = QAction("Hide", window)
        self._toggle_action.triggered.connect(window._toggle)
        menu.addAction(self._toggle_action)
        quit_action = QAction("Quit", window)
        quit_action.triggered.connect(window._quit)
        menu.addAction(quit_action)
        menu.aboutToShow.connect(self._refresh_menu)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_activated)
        self.tray.show()

    def _refresh_menu(self):
        self._toggle_action.setText(
            "Show" if self._window.isHidden() else "Hide")

    def _on_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger,
                      QSystemTrayIcon.DoubleClick):
            self._window._toggle()

    def hide(self):
        if self.tray is not None:
            self.tray.hide()


class HotkeyThread(QThread):
    """Windows-only global hotkeys: Ctrl+Alt+K (id 1, VK 0x4B) and
    Ctrl+Alt+J (id 2, VK 0x4A), via Win32 RegisterHotKey through
    ctypes. The correct import is BOTH `import ctypes` AND `import
    ctypes.wintypes` at module top: plain `import ctypes` does NOT
    import ctypes.wintypes, and MSG/HWND/etc. live there (that was
    the old Tkinter hotkey bug). On non-Windows the thread exits
    immediately and registers nothing."""

    toggleRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tid = None

    def run(self):
        if not _is_windows():
            return
        try:
            user32 = ctypes.windll.user32
        except Exception:
            return
        mod = 0x0002 | 0x0001  # MOD_CONTROL | MOD_ALT
        wm_hotkey = 0x0312
        registered = []
        try:
            self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
            for hid, vk in ((1, 0x4B), (2, 0x4A)):
                if user32.RegisterHotKey(None, hid, mod, vk):
                    registered.append(hid)
            if not registered:
                return
            msg = ctypes.wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == wm_hotkey:
                    self.toggleRequested.emit()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            for hid in registered:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass

    def stop(self):
        """Wake the message loop so run() can exit."""
        if self._tid is None or not _is_windows():
            return
        try:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012,
                                                    0, 0)
        except Exception:
            pass


# ---------------------------------------------------------------- self-test
# Headless logic checks only: no QApplication, no window. Run with:
#   python3 widget_qt.py --self-test
# Prints one PASS/FAIL line per check, a summary line, and exits 0
# when every check passes, 1 otherwise.


def run_self_tests():
    import io
    from unittest import mock

    results = []

    def check(name, cond, detail=""):
        results.append(bool(cond))
        line = ("PASS: " if cond else "FAIL: ") + name
        if not cond and detail:
            line += " - " + detail
        print(line)

    # -- fuzzy helpers (same formula as server.py) ----------------------
    check("normalize strips punctuation",
          _normalize("Check-Laptop Health!") == "check laptop health")
    check("stem words split camel case",
          _stem_words("Check-LaptopHealth.ps1")
          == ["check", "laptop", "health"])
    score, _text = _fuzzy_candidate_score("clh", "check laptop health")
    check("acronym initials score 0.85", score >= 0.85,
          "got %.3f" % score)
    score, _text = _fuzzy_candidate_score("check laptop health",
                                          "check laptop health")
    check("exact match scores 1.0", score == 1.0, "got %.3f" % score)
    scripts = [
        {"id": "a/Check-LaptopHealth.ps1",
         "name": "Check-LaptopHealth.ps1",
         "description": "Checks laptop health",
         "aliases": [], "examples": []},
        {"id": "a/Fail.cmd", "name": "Fail.cmd",
         "description": "Always fails", "aliases": [], "examples": []},
    ]
    scored = _fuzzy_scores("check laptop", scripts, {})
    check("fuzzy top match is laptop health",
          bool(scored) and scored[0][2]["id"]
          == "a/Check-LaptopHealth.ps1",
          "got %s" % ([s[2]["id"] for s in scored],))
    check("fuzzy top raw clears accept threshold",
          bool(scored) and scored[0][1] >= FUZZY_ACCEPT,
          "got %.3f" % (scored[0][1] if scored else 0.0,))
    check("fuzzy nonsense query matches nothing",
          _fuzzy_scores("zzzqqq", scripts, {}) == [])
    scored = _fuzzy_scores("check laptop", scripts,
                           {"a/Fail.cmd": {"runs": 99}})
    check("recents boost never hides the true top match",
          bool(scored) and scored[0][2]["id"]
          == "a/Check-LaptopHealth.ps1")

    # -- ask parsing -----------------------------------------------------
    check("ask number in range", _parse_ask_number("3", 4) == 3)
    check("ask number zero rejected", _parse_ask_number("0", 4) is None)
    check("ask number out of range rejected",
          _parse_ask_number("9", 4) is None)
    check("ask non-number rejected", _parse_ask_number("all", 4) is None)
    check("ask empty rejected", _parse_ask_number("", 4) is None)

    # -- plan building ----------------------------------------------------
    mut = {"id": "a/Fix.cmd", "name": "Fix.cmd", "risk": "mutating"}
    plan = build_plan(mut, "Selected from the script list")
    check("plan carries script id", plan["script_id"] == "a/Fix.cmd")
    check("plan marks mutating", plan["mutating"] is True)
    check("plan args always empty", plan["args"] == [])
    check("plan why is display text only",
          plan["why"] == "Selected from the script list")
    ro = {"id": "a/Check.cmd", "name": "Check.cmd", "risk": "read-only"}
    check("plan marks read-only",
          build_plan(ro, "x")["mutating"] is False)

    # -- confirmation expiry (60 s, same as server.py) --------------------
    check("confirmation fresh at 30 s",
          _confirm_expired(1000.0, now=1030.0) is False)
    check("confirmation live at exactly 60 s",
          _confirm_expired(1000.0, now=1060.0) is False)
    check("confirmation expired past 60 s",
          _confirm_expired(1000.0, now=1060.1) is True)

    # -- run-all stop rule -------------------------------------------------
    check("run-all continues on ok",
          _run_all_should_stop(200, {"ok": True}) is False)
    check("run-all stops on ok false",
          _run_all_should_stop(200, {"ok": False}) is True)
    check("run-all stops on http error",
          _run_all_should_stop(500, {"ok": False}) is True)
    check("run-all stops when unreachable",
          _run_all_should_stop(None, "refused") is True)

    # -- output snippet rule ----------------------------------------------
    check("snippet is first stdout line",
          _snippet("hello\nworld", "") == "hello")
    check("snippet falls back to stderr",
          _snippet("", "oops\nmore") == "oops")
    check("snippet empty output placeholder",
          _snippet("", "") == "(no output)")
    check("snippet truncates to 28 chars",
          _snippet("x" * 40, "") == "x" * 28)

    # -- constants ----------------------------------------------------------
    check("server is literal 127.0.0.1:8422",
          SERVER == "http://127.0.0.1:8422")
    check("fuzzy accept threshold 0.6", FUZZY_ACCEPT == 0.6)
    check("fuzzy show threshold 0.3", FUZZY_SHOW == 0.3)
    check("confirm timeout 60 s", CONFIRM_TIMEOUT == 60)
    check("ctypes.wintypes.MSG resolves",
          hasattr(ctypes.wintypes, "MSG"))

    # -- API client: URL / payload / header construction -------------------
    class _FakeResponse:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    captured = []

    def _fake_urlopen(req, timeout=None):
        captured.append(req)
        return _FakeResponse(200, b'{"ok": true}')

    api = Api()
    with mock.patch.object(urllib.request, "urlopen", _fake_urlopen):
        status, data = api.request("POST", "/api/run",
                                   {"name": "a/x.ps1"}, token="tok123",
                                   timeout=5)
        check("api run returns status", status == 200)
        check("api run returns json", data == {"ok": True})
        req = captured[0]
        check("api run url is server + /api/run",
              req.full_url == SERVER + "/api/run",
              "got %s" % req.full_url)
        check("api run sends bearer token",
              req.get_header("Authorization") == "Bearer tok123")
        body = json.loads(req.data.decode("utf-8"))
        check("api run body is {name: id}", body == {"name": "a/x.ps1"})
        captured.clear()
        status, data = api.request("GET", "/api/scripts", timeout=5)
        check("api get scripts url",
              captured[0].full_url == SERVER + "/api/scripts")
        check("api get sends no auth header without token",
              captured[0].get_header("Authorization") is None)
        captured.clear()
        status, data = api.request("POST", "/api/ask",
                                   {"text": "check health"},
                                   token="tok123", timeout=5)
        check("api ask url", captured[0].full_url == SERVER + "/api/ask")
        check("api ask body is {text}",
              json.loads(captured[0].data.decode("utf-8"))
              == {"text": "check health"})
        captured.clear()
        status, data = api.request("POST", "/api/confirm",
                                   {"run_id": "abc", "yes": True},
                                   token="tok123", timeout=5)
        check("api confirm body is {run_id, yes}",
              json.loads(captured[0].data.decode("utf-8"))
              == {"run_id": "abc", "yes": True})

    def _fake_401(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {},
            io.BytesIO(b'{"error":"unauthorized"}'))

    with mock.patch.object(urllib.request, "urlopen", _fake_401):
        status, data = api.request("POST", "/api/run",
                                   {"name": "a/x.ps1"}, token="bad",
                                   timeout=5)
        check("api maps 401 to status 401", status == 401)
        check("api maps 401 body", data == {"error": "unauthorized"})

    # -- API client: no server listening (closed port, not 8422) ----------
    old_server = SERVER
    try:
        globals()["SERVER"] = "http://127.0.0.1:1"
        status, data = Api().request("GET", "/api/scripts", timeout=2)
        check("api no server returns status None", status is None)
        check("api no server returns message",
              isinstance(data, str) and len(data) > 0)
    finally:
        globals()["SERVER"] = old_server

    passed = sum(results)
    print("SELF-TEST: %d passed, %d failed"
          % (passed, len(results) - passed))
    return 0 if passed == len(results) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="KeepTheScriptFlow widget (Qt)")
    parser.add_argument("--self-test", action="store_true",
                        help="run headless logic checks and exit")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_tests()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont(THEME["font"], 9))
    app.setStyleSheet(build_stylesheet())
    window = WidgetWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
