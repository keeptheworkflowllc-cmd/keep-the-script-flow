#!/usr/bin/env python3
# Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
"""KeepTheScriptFlow floating widget (widget.pyw) — Python stdlib only.

A small frameless, always-on-top window on the Windows desktop: the
full script list up front, an ask box on top of it, and a
status/output area. It talks to the local server on
http://127.0.0.1:8422 with the same bearer token as the dashboard.

THE LIST IS THE PRIMARY PATH. On startup the widget loads the full
script list from GET /api/scripts and shows every script as a
clickable row (number + name + one-line description + Run button).
Clicking a row runs that script directly through POST /api/run, with
a confirmation popup for mutating scripts. That path uses only the
list and run endpoints — it does NOT depend on the router, the
embeddings, or any model, so it keeps working even if the ask box,
the router, or the LLM is down or returns nothing. The ask box
(POST /api/ask) is a convenience on top; the list is the fallback
that always works.

The rows are numbered, and the ask box accepts a number: typing "3"
runs script 3 (with the confirmation popup if it is mutating), and
"all" runs every script in list order, one at a time, logging each —
after one confirmation that lists exactly what will run, and stopping
on the first error. When the router cannot match a request, the widget
points at the numbered list, so the user can just type a number
instead of rewording.

Row numbers are stable scan-order numbers: pinned scripts move to
the top of the display, but their numbers do not change, so typing a
number always runs the same script.

Fuzzy first, zero model cost: as the user types in the ask box, the
visible list live-filters by fuzzy match (difflib + substring +
acronym, the same scoring as server.py — keep the two in sync).
Enter runs the top match when its fuzzy score is good enough, and
only after confirmation if it is mutating; otherwise Enter asks the
server router (keyword -> fuzzy -> embeddings -> LLM). Recents
favourites: the server keeps {runs, last_run, pinned} per script
(GET /api/recents); candidates rank by fuzzy score x (1 + log10(1 +
runs)), and a star toggles a pin to the top (POST /api/pin).

Keyboard: number keys 1-9 run that row, Up/Down move the selection,
Enter runs the selected row. (Digits typed in the ask box itself go
to the ask box — type the number there and press Enter instead.)
Each row shows its last result — a check or cross, the exit code,
and a short output snippet — until the next action.

Confirmations are typed plans: the router returns {script_id, name,
why, mutating, args}, and the confirmation dialog shows that plan
plus a View option that shows the script read-only. args is always
empty and LLM text is only ever displayed as the "why" — it never
becomes a command line; a run executes only the allowlisted script
id. "All" confirms once with the ordered list shown, runs
sequentially, and stops on the first error.

Because the server may still be starting at logon, the widget also
keeps a cache of the last-known script list (widget-scripts-cache.json
next to this file). If the server is briefly unreachable at startup,
the cached list still shows, marked stale with a "server offline"
note, and it refreshes as soon as the server answers.

The token is asked for once with a masked entry, kept in memory only
for this session, sent only as an Authorization: Bearer header, and
never written to a file, a URL, or a log. Forget token clears it.

Run it with start-widget.ps1 (pythonw, no console window), or:
    pythonw widget.pyw
Flags: --self-test (open the window, close after ~1.5 s, exit 0 —
used by the VM test under a virtual display).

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
import queue
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = "http://127.0.0.1:8422"
POSITION_FILE = os.path.join(HERE, "widget-position.json")
CACHE_FILE = os.path.join(HERE, "widget-scripts-cache.json")
WIDTH, HEIGHT = 340, 500
SERVER_RETRY_SECONDS = 30
SERVER_RETRY_INTERVAL = 2
ASK_TIMEOUT = 300  # the router may load a model on first use
RUN_TIMEOUT = 330
FUZZY_ACCEPT = 0.6   # same as server.py — keep in sync
FUZZY_SHOW = 0.3     # show a row in the live filter at this score

# ---------------------------------------------------------------- look
# All style values live here — one place to tweak the look. The widget
# is Kip, a friendly character: a canvas-drawn round face in the
# header (no image files, so the deploy stays the same files), a warm
# paper body, and a speech-bubble ask area. The web page uses the
# same palette (see index.html).
THEME = {
    "font": "Segoe UI",
    "font_mono": "Consolas",
    "header_bg": "#1e40af",    # deep blue - header + window edge
    "header_hover": "#3b82f6",
    "body_bg": "#eaf2fb",      # pale blue - main body
    "card_bg": "#ffffff",      # script rows
    "card_border": "#d7e3f4",
    "text": "#0f2a4a",
    "muted": "#64748b",
    "text_on_dark": "#ffffff",
    "subtle_on_dark": "#bfdbfe",
    "accent": "#2563eb",        # blue - Run buttons, highlights
    "accent_dark": "#1d4ed8",
    "success": "#16a34a",
    "error": "#dc2626",
    "warn": "#d97706",
    "bubble_bg": "#dbeafe",    # speech bubble (ask + answers)
    "bubble_text": "#1e3a5f",
    "output_bg": "#0f2a4a",    # script-output console
    "output_fg": "#dbeafe",
    "face": "#93c5fd",         # Kip's face
    "face_outline": "#1e40af",
    "face_dark": "#0f2a4a",    # eyes / smile
    "cheek": "#60a5fa",
    "select_bg": "#dbeafe",    # selected row (light tint of accent)
    "row_hover": "#eff6ff",
    "star": "#f59e0b",
    "star_off": "#94a3b8",
    "btn_hover": "#e0ebf9",
    "btn_disabled_bg": "#e2e8f0",
    "btn_disabled_fg": "#94a3b8",
    "accent_disabled": "#93c5fd",
}
ROW_BG = THEME["card_bg"]
SELECT_BG = THEME["select_bg"]


def _is_windows():
    return os.name == "nt"


# -- system-tray + hotkey plumbing (Windows only at runtime) ---------
# The definitions below are inert on other platforms: they only build
# ctypes structures, and nothing calls the Windows functions unless
# _is_windows() is true. Keep them at module level so both the
# background win thread and _quit can use them.
_TRAY_CB_MSG = 0x8001          # WM_APP + 1, tray-icon callback
_TRAY_NIM_ADD = 0x0
_TRAY_NIM_DELETE = 0x2
_TRAY_NIF_MESSAGE = 0x1
_TRAY_NIF_ICON = 0x2
_TRAY_NIF_TIP = 0x4
_TRAY_WM_LBUTTONUP = 0x0202
_TRAY_WM_RBUTTONUP = 0x0205
_TRAY_WM_LBUTTONDBLCLK = 0x0203
_TRAY_WM_HOTKEY = 0x0312
_TRAY_HWND_MESSAGE = -3
_TRAY_ICON_FILE = os.path.join(HERE, "kip.ico")


class _NotifyIconData(ctypes.Structure):
    """NOTIFYICONDATAW, version-3 layout (through dwInfoFlags)."""
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("hWnd", ctypes.wintypes.HWND),
        ("uID", ctypes.wintypes.UINT),
        ("uFlags", ctypes.wintypes.UINT),
        ("uCallbackMessage", ctypes.wintypes.UINT),
        ("hIcon", ctypes.wintypes.HICON),
        ("szTip", ctypes.wintypes.WCHAR * 128),
        ("dwState", ctypes.wintypes.DWORD),
        ("dwStateMask", ctypes.wintypes.DWORD),
        ("szInfo", ctypes.wintypes.WCHAR * 256),
        ("uVersion", ctypes.wintypes.UINT),
        ("szInfoTitle", ctypes.wintypes.WCHAR * 64),
        ("dwInfoFlags", ctypes.wintypes.DWORD),
    ]


_WndProcType = ctypes.WINFUNCTYPE(
    ctypes.wintypes.LRESULT, ctypes.wintypes.HWND,
    ctypes.wintypes.UINT, ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM)


class _WndClass(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.wintypes.UINT),
        ("lpfnWndProc", _WndProcType),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.wintypes.HINSTANCE),
        ("hIcon", ctypes.wintypes.HICON),
        ("hCursor", ctypes.wintypes.HCURSOR),
        ("hbrBackground", ctypes.wintypes.HBRUSH),
        ("lpszMenuName", ctypes.wintypes.LPCWSTR),
        ("lpszClassName", ctypes.wintypes.LPCWSTR),
    ]


def _normalize(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _stem_words(name):
    stem = os.path.splitext(name)[0]
    stem = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", stem) if w]


def _fuzzy_candidate_score(query, cand):
    """(score 0..1, matched_text) for one candidate text. Best of
    whole-string ratio, substring, and acronym initials — the same
    formula as server.py, kept in sync so the widget's live filter
    agrees with the router."""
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


# ---------------------------------------------------------------- widget
class WidgetApp:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import messagebox, scrolledtext, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.scrolledtext = scrolledtext
        self.simpledialog = simpledialog
        self.root = root
        self.api = Api()
        self.scripts = []          # full list, scan order (numbers)
        self.displayed_scripts = []  # what the list shows right now
        self.recents = {}          # script id -> {runs, last_run, pinned}
        self.list_stale = False    # True while showing the cached list
        self.last_results = {}     # script id -> {ok, exit_code, snippet}
        self._running = set()      # script ids currently executing
        self._row_widgets = {}     # script id -> {frame, labels, state}
        self._filter_text = ""     # current live-filter text ("" = none)
        self._filter_top_raw = 0.0  # raw fuzzy of the top filtered row
        self.selected_idx = 0      # selection within displayed_scripts
        self._hover_sid = None     # script id under the pointer, or None
        self._plan_ctx = None      # active plan dialog context
        self._queue = queue.Queue()
        self._drag = None
        self._server_up = False

        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.95)
        root.configure(bg=THEME["body_bg"])
        self._load_position()

        # ttk (clam theme) for the buttons — the native look on
        # Windows; clam is the best-looking theme shipped with Tk.
        self._style = ttk.Style(root)
        try:
            self._style.theme_use("clam")
        except Exception:
            pass
        self._style.configure(
            "TButton", font=(THEME["font"], 9), padding=(10, 4),
            background=THEME["card_bg"], foreground=THEME["text"],
            borderwidth=1, relief="flat")
        self._style.map(
            "TButton",
            background=[("active", THEME["btn_hover"]),
                        ("disabled", THEME["btn_disabled_bg"])],
            foreground=[("disabled", THEME["btn_disabled_fg"])])
        self._style.configure(
            "Accent.TButton", background=THEME["accent"],
            foreground=THEME["text_on_dark"],
            font=(THEME["font"], 9, "bold"))
        self._style.map(
            "Accent.TButton",
            background=[("active", THEME["accent_dark"]),
                        ("disabled", THEME["accent_disabled"])],
            foreground=[("disabled", THEME["text_on_dark"])])

        # Header (drag handle) — Kip's face, drawn with canvas
        # shapes only (no image files), and her name.
        header = tk.Frame(root, bg=THEME["header_bg"], height=56)
        header.pack(fill="x")
        header.pack_propagate(False)
        self.face = tk.Canvas(header, width=60, height=48,
                              bg=THEME["header_bg"],
                              highlightthickness=0)
        self.face.pack(side="left", padx=(8, 2), pady=4)
        self._draw_face()
        self._expression = "idle"
        self._expr_gen = 0
        # Server-status light, tucked at the face's lower-right
        # corner like a presence dot. Same widget/attribute as
        # before, so _set_dot keeps working unchanged.
        self.dot = tk.Canvas(header, width=12, height=12,
                             bg=THEME["header_bg"], highlightthickness=0)
        self.dot.place(x=46, y=40)
        self._dot_id = self.dot.create_oval(1, 1, 11, 11,
                                            fill=THEME["error"], outline="")
        name_frame = tk.Frame(header, bg=THEME["header_bg"])
        name_frame.pack(side="left", pady=6)
        title = tk.Label(name_frame, text="Kip",
                         fg=THEME["text_on_dark"], bg=THEME["header_bg"],
                         font=(THEME["font"], 14, "bold"), anchor="w")
        title.pack(fill="x")
        subtitle = tk.Label(name_frame, text="KeepTheScriptFlow",
                            fg=THEME["subtle_on_dark"],
                            bg=THEME["header_bg"],
                            font=(THEME["font"], 9), anchor="w")
        subtitle.pack(fill="x")
        quit_btn = tk.Button(header, text="\u00d7",
                             fg=THEME["text_on_dark"],
                             bg=THEME["header_bg"], bd=0,
                             font=(THEME["font"], 13, "bold"),
                             activebackground=THEME["error"],
                             command=self._quit)
        quit_btn.pack(side="right", padx=(0, 6))
        menu_btn = tk.Button(header, text="\u2630",
                             fg=THEME["text_on_dark"],
                             bg=THEME["header_bg"], bd=0,
                             font=(THEME["font"], 11),
                             activebackground=THEME["header_hover"],
                             command=self._show_menu)
        menu_btn.pack(side="right", padx=(0, 2))
        for w in (header, self.face, name_frame, title, subtitle):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)

        # Ask box (convenience on top of the list) — a speech bubble
        # from Kip: the entry and her reply share one warm bubble.
        bubble = tk.Frame(root, bg=THEME["bubble_bg"])
        bubble.pack(fill="x", padx=8, pady=(8, 0))
        ask_frame = tk.Frame(bubble, bg=THEME["bubble_bg"])
        ask_frame.pack(fill="x", padx=6, pady=(6, 0))
        self.ask_entry = tk.Entry(
            ask_frame, font=(THEME["font"], 10), bg=THEME["card_bg"],
            fg=THEME["text"], relief="flat", highlightthickness=1,
            highlightbackground=THEME["card_border"],
            highlightcolor=THEME["accent"],
            insertbackground=THEME["text"])
        self.ask_entry.pack(side="left", fill="x", expand=True,
                            padx=(0, 4), pady=2)
        self.ask_entry.bind("<Return>", lambda _e: self._on_ask())
        self.ask_entry.bind("<KeyRelease>", lambda _e: self._apply_filter())
        self.ask_entry.insert(0, "Ask Kip, or type a number / all")
        self.ask_entry.bind("<FocusIn>", self._clear_ask_hint)
        ask_btn = ttk.Button(ask_frame, text="Ask", style="Accent.TButton",
                             command=self._on_ask)
        ask_btn.pack(side="right", pady=2)
        self.answer_label = tk.Label(
            bubble, text="", fg=THEME["bubble_text"],
            bg=THEME["bubble_bg"], font=(THEME["font"], 9),
            wraplength=WIDTH - 40, justify="left")
        self.answer_label.pack(fill="x", padx=8, pady=(2, 6))

        # Script list — the primary path. Scrollable rows: star,
        # number + name, one-line description, Run button. A row click
        # runs it; arrow keys move the selection.
        self.list_label = tk.Label(root, text="Scripts — click a row "
                                              "to run it",
                                   fg=THEME["muted"],
                                   bg=THEME["body_bg"],
                                   font=(THEME["font"], 9, "bold"),
                                   anchor="w")
        self.list_label.pack(fill="x", padx=10, pady=(6, 0))
        list_frame = tk.Frame(root, bg=THEME["body_bg"])
        list_frame.pack(fill="both", expand=True, padx=8, pady=(2, 4))
        self.canvas = tk.Canvas(list_frame, bg=THEME["card_bg"],
                                highlightthickness=0)
        scrollbar = tk.Scrollbar(list_frame, orient="vertical",
                                 command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.rows_frame = tk.Frame(self.canvas, bg=THEME["card_bg"])
        self.canvas.create_window((0, 0), window=self.rows_frame,
                                  anchor="nw", width=WIDTH - 42)
        self.rows_frame.bind("<Configure>",
                             lambda _e: self.canvas.configure(
                                 scrollregion=self.canvas.bbox("all")))
        self.canvas.bind_all("<MouseWheel>",
                             lambda e: self.canvas.yview_scroll(
                                 -1 if e.delta > 0 else 1, "units"))

        # Status / output area (scrollable, capped) — the console
        # bubble under Kip's reply.
        tk.Label(root, text="Output", fg=THEME["muted"],
                 bg=THEME["body_bg"], font=(THEME["font"], 9, "bold"),
                 anchor="w").pack(fill="x", padx=10)
        self.output = scrolledtext.ScrolledText(
            root, height=7, font=(THEME["font_mono"], 9), state="disabled",
            bg=THEME["output_bg"], fg=THEME["output_fg"],
            relief="flat", highlightthickness=0)
        self.output.pack(fill="x", padx=8, pady=(0, 4))

        # Footer.
        footer = tk.Frame(root, bg=THEME["body_bg"])
        footer.pack(fill="x", padx=8, pady=(0, 8))
        self.status_label = tk.Label(footer, text="Starting…",
                                     fg=THEME["muted"],
                                     bg=THEME["body_bg"],
                                     font=(THEME["font"], 9), anchor="w")
        self.status_label.pack(side="left", fill="x", expand=True)
        ttk.Button(footer, text="Refresh",
                   command=self._refresh_list).pack(side="right",
                                                    padx=(4, 0))
        ttk.Button(footer, text="Forget token",
                   command=self._forget_token).pack(side="right")

        # Keyboard: digits run that row, arrows move the selection,
        # Enter runs the selected row. The guards in each handler keep
        # the ask entry (and dialogs) in charge of their own keys.
        root.bind("<Up>", lambda _e: self._on_arrow(-1))
        root.bind("<Down>", lambda _e: self._on_arrow(1))
        root.bind("<Return>", lambda _e: self._on_root_return())
        for n in range(1, 10):
            root.bind(f"<KeyPress-{n}>",
                      lambda _e, n=n: self._on_digit_key(n))

        # Show the cached list immediately (marked stale) so the widget
        # is useful even before the server answers; then retry the
        # server in the background and refresh when it answers.
        cached = self._load_cache()
        if cached:
            self.scripts = cached
            self.list_stale = True
            self._recompute_display()
            self._set_status("Server offline — showing last-known list.")
        else:
            self._recompute_display()
            self._set_status("Waiting for server…")
        self._start_server_retry()
        self.root.after(100, self._drain_queue)
        if _is_windows():
            self._start_win_thread()
            self.root.after(200, self._round_corners)

    # -- position ------------------------------------------------------
    def _screen_bounds(self):
        """(x, y, width, height) of the virtual screen, or the primary
        screen as a fallback."""
        if _is_windows():
            try:
                user32 = ctypes.windll.user32
                return (user32.GetSystemMetrics(76),
                        user32.GetSystemMetrics(77),
                        user32.GetSystemMetrics(78),
                        user32.GetSystemMetrics(79))
            except Exception:
                pass
        self.root.update_idletasks()
        return (0, 0, self.root.winfo_screenwidth(),
                self.root.winfo_screenheight())

    def _load_position(self):
        x, y = None, None
        try:
            with open(POSITION_FILE, encoding="utf-8") as f:
                pos = json.load(f)
            x, y = int(pos["x"]), int(pos["y"])
        except (OSError, ValueError, KeyError, TypeError):
            x, y = None, None
        if x is None:
            # Default: top-right of the primary screen.
            self.root.update_idletasks()
            x = max(0, self.root.winfo_screenwidth() - WIDTH - 20)
            y = 60
        sx, sy, sw, sh = self._screen_bounds()
        x = max(sx, min(x, sx + sw - 80))
        y = max(sy, min(y, sy + sh - 80))
        self.root.geometry(f"{WIDTH}x{HEIGHT}+{x}+{y}")

    def _save_position(self):
        try:
            with open(POSITION_FILE, "w", encoding="utf-8") as f:
                json.dump({"x": self.root.winfo_x(),
                           "y": self.root.winfo_y()}, f)
        except OSError:
            pass

    # -- drag ----------------------------------------------------------
    def _drag_start(self, event):
        self._drag = (event.x_root - self.root.winfo_x(),
                      event.y_root - self.root.winfo_y())

    def _drag_move(self, event):
        if not self._drag:
            return
        x = event.x_root - self._drag[0]
        y = event.y_root - self._drag[1]
        self.root.geometry(f"+{x}+{y}")

    def _drag_end(self, _event):
        self._drag = None
        self._save_position()

    # -- menu / hide / quit --------------------------------------------
    def _show_menu(self):
        menu = self.tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Hide (tray icon or Ctrl+Alt+K to show)",
                         command=self._hide)
        menu.add_command(label="Quit", command=self._quit)
        menu.tk_popup(self.root.winfo_pointerx(),
                      self.root.winfo_pointery())

    def _show_tray_menu(self):
        """Right-click menu on the tray icon (Tk thread)."""
        menu = self.tk.Menu(self.root, tearoff=0)
        if self.root.state() == "withdrawn":
            menu.add_command(label="Show Kip", command=self._show)
        else:
            menu.add_command(label="Hide Kip", command=self._hide)
        menu.add_command(label="Quit", command=self._quit)
        menu.tk_popup(self.root.winfo_pointerx(),
                      self.root.winfo_pointery())

    def _round_corners(self):
        """Round the frameless window's corners (Windows 11 style).
        Best effort: if it fails, the window just stays square."""
        if not _is_windows():
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            hwnd = self.root.winfo_id()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            rgn = gdi32.CreateRoundRectRgn(0, 0, w, h, 18, 18)
            if rgn:
                user32.SetWindowRgn(hwnd, rgn, True)
        except Exception:
            pass

    def _hide(self):
        self.root.withdraw()

    def _show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.ask_entry.focus_set()

    def _toggle(self):
        if self.root.state() == "withdrawn":
            self._show()
        else:
            self._hide()

    def _quit(self):
        self._save_position()
        try:
            hwnd = getattr(self, "_tray_hwnd", None)
            shell32 = getattr(self, "_shell32", None)
            if hwnd and shell32 is not None:
                nid = _NotifyIconData()
                nid.cbSize = ctypes.sizeof(_NotifyIconData)
                nid.hWnd = hwnd
                nid.uID = 1
                shell32.Shell_NotifyIconW(_TRAY_NIM_DELETE,
                                          ctypes.byref(nid))
        except Exception:
            pass
        self.root.destroy()

    def _start_win_thread(self):
        """Windows-only: one background thread owns a message-only
        window that does two jobs - the Ctrl+Alt+K / Ctrl+Alt+J
        show/hide hotkeys, and the system-tray icon (Kip's face).
        Clicking the tray icon toggles the widget; right-clicking
        it offers Show / Hide / Quit. Everything hands back to the
        Tk thread with root.after. Registration is retried forever
        and every outcome is logged to %TEMP%\\ktsf-widget.log so a
        dead hotkey or tray icon can be diagnosed instead of
        guessed at. If the message window cannot be created, the
        hotkeys fall back to plain thread registration."""
        log_path = os.path.join(os.environ.get("TEMP", HERE),
                                "ktsf-widget.log")

        def _log(line):
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
            except OSError:
                pass

        def _loop():
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                MOD_CONTROL, MOD_ALT = 0x0002, 0x0001
                combos = [(1, MOD_CONTROL | MOD_ALT, 0x4B, "Ctrl+Alt+K"),
                          (2, MOD_CONTROL | MOD_ALT, 0x4A, "Ctrl+Alt+J")]

                def _wndproc(hwnd, msg, wparam, lparam):
                    if msg == _TRAY_WM_HOTKEY:
                        self.root.after(0, self._toggle)
                        return 0
                    if msg == _TRAY_CB_MSG:
                        if lparam in (_TRAY_WM_LBUTTONUP,
                                     _TRAY_WM_LBUTTONDBLCLK):
                            self.root.after(0, self._toggle)
                        elif lparam == _TRAY_WM_RBUTTONUP:
                            self.root.after(0, self._show_tray_menu)
                        return 0
                    if msg == 0x0002:  # WM_DESTROY
                        user32.PostQuitMessage(0)
                        return 0
                    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

                self._wndproc = _WndProcType(_wndproc)  # keep alive
                hinst = kernel32.GetModuleHandleW(None)
                cls = _WndClass()
                cls.lpfnWndProc = self._wndproc
                cls.hInstance = hinst
                cls.lpszClassName = "KipTrayWindow"
                class_ok = bool(user32.RegisterClassW(ctypes.byref(cls)))
                if not class_ok:
                    _log("FAILED to register tray window class err=" +
                         str(ctypes.get_last_error()))

                def _tray_add(hwnd):
                    hicon = None
                    if os.path.exists(_TRAY_ICON_FILE):
                        hicon = user32.LoadImageW(
                            None, _TRAY_ICON_FILE, 1, 0, 0, 0x00000010)
                    if not hicon:
                        hicon = user32.LoadIconW(None, 32512)
                    nid = _NotifyIconData()
                    nid.cbSize = ctypes.sizeof(_NotifyIconData)
                    nid.hWnd = hwnd
                    nid.uID = 1
                    nid.uFlags = (_TRAY_NIF_MESSAGE | _TRAY_NIF_ICON |
                                  _TRAY_NIF_TIP)
                    nid.uCallbackMessage = _TRAY_CB_MSG
                    nid.hIcon = hicon
                    nid.szTip = "Kip - KeepTheScriptFlow"
                    if shell32.Shell_NotifyIconW(_TRAY_NIM_ADD,
                                                  ctypes.byref(nid)):
                        _log("tray icon added")
                        return True
                    _log("FAILED to add tray icon err=" +
                         str(ctypes.get_last_error()))
                    return False

                def _tray_remove(hwnd):
                    nid = _NotifyIconData()
                    nid.cbSize = ctypes.sizeof(_NotifyIconData)
                    nid.hWnd = hwnd
                    nid.uID = 1
                    shell32.Shell_NotifyIconW(_TRAY_NIM_DELETE,
                                              ctypes.byref(nid))

                while True:
                    hwnd = None
                    if class_ok:
                        hwnd = user32.CreateWindowExW(
                            0, "KipTrayWindow", "Kip", 0, 0, 0, 0, 0,
                            _TRAY_HWND_MESSAGE, None, hinst, None)
                    via_window = bool(hwnd)
                    if via_window:
                        self._tray_hwnd = hwnd
                        self._shell32 = shell32
                        _tray_add(hwnd)
                    registered = []
                    for hid, mods, vk, name in combos:
                        if user32.RegisterHotKey(hwnd, hid, mods, vk):
                            registered.append((hid, name))
                            _log("registered " + name)
                        else:
                            _log("FAILED to register " + name +
                                 " err=" + str(ctypes.get_last_error()))
                    if not registered and not via_window:
                        time.sleep(5)
                        continue
                    try:
                        msg = ctypes.wintypes.MSG()
                        while user32.GetMessageW(ctypes.byref(msg),
                                                 None, 0, 0) != 0:
                            if not via_window and \
                                    msg.message == _TRAY_WM_HOTKEY:
                                self.root.after(0, self._toggle)
                            user32.TranslateMessage(ctypes.byref(msg))
                            user32.DispatchMessageW(ctypes.byref(msg))
                    except Exception:
                        _log("win thread error:\n" + traceback.format_exc())
                    finally:
                        for hid, name in registered:
                            user32.UnregisterHotKey(hwnd, hid)
                        if via_window:
                            _tray_remove(hwnd)
                            user32.DestroyWindow(hwnd)
                            self._tray_hwnd = None
                    _log("win thread loop ended; re-registering")
                    time.sleep(1)
            except Exception:
                _log("win thread died:\n" + traceback.format_exc())

        threading.Thread(target=_loop, daemon=True).start()

    # -- status / output ------------------------------------------------
    def _set_status(self, text):
        self.status_label.configure(text=text)

    def _set_dot(self, color):
        self.dot.itemconfigure(self._dot_id, fill=color)

    # -- Kip's face (canvas shapes only — no image files) --------------
    def _draw_face(self):
        """Draw Kip once: a round face with eyes, brows, cheeks and
        a smile. Every expression below only moves or hides these
        items, so the face can react without being redrawn."""
        c = self.face
        dark = THEME["face_dark"]
        self._face = {}
        self._face["tuft"] = c.create_arc(
            18, 0, 32, 10, start=0, extent=180, outline=dark, width=2,
            style="arc")
        self._face["face"] = c.create_oval(
            5, 3, 47, 45, fill=THEME["face"], outline=THEME["face_outline"],
            width=2)
        self._face["cheek_l"] = c.create_oval(
            10, 26, 16, 31, fill=THEME["cheek"], outline="")
        self._face["cheek_r"] = c.create_oval(
            36, 26, 42, 31, fill=THEME["cheek"], outline="")
        self._face["brow_l"] = c.create_line(14, 12, 22, 11, fill=dark,
                                             width=2)
        self._face["brow_r"] = c.create_line(32, 11, 40, 12, fill=dark,
                                             width=2)
        self._face["eye_l"] = c.create_oval(15, 17, 23, 25, fill=dark,
                                            outline="")
        self._face["eye_r"] = c.create_oval(31, 17, 39, 25, fill=dark,
                                            outline="")
        self._face["glint_l"] = c.create_oval(17, 18, 19, 20, fill="white",
                                              outline="")
        self._face["glint_r"] = c.create_oval(33, 18, 35, 20, fill="white",
                                              outline="")
        # Happy closed eyes (^^) — hidden until the happy expression.
        self._face["happy_l"] = c.create_arc(
            15, 17, 23, 25, start=0, extent=180, outline=dark, width=2,
            style="arc", state="hidden")
        self._face["happy_r"] = c.create_arc(
            31, 17, 39, 25, start=0, extent=180, outline=dark, width=2,
            style="arc", state="hidden")
        self._face["mouth"] = c.create_arc(
            19, 27, 33, 37, start=200, extent=140, outline=dark, width=2,
            style="arc")
        self._face["mouth_flat"] = c.create_line(20, 32, 32, 32,
                                                 fill=dark, width=2,
                                                 state="hidden")
        self._face["mouth_o"] = c.create_oval(22, 29, 30, 37,
                                              outline=dark, width=2,
                                              state="hidden")
        # Thinking dots — hidden until the thinking expression.
        # Top-left corner of the canvas: clear of the face and the
        # name next to it.
        self._face["dots"] = c.create_text(
            1, 0, text="…", anchor="nw",
            font=(THEME["font"], 10, "bold"), fill=THEME["subtle_on_dark"],
            state="hidden")

    def _set_expression(self, name, revert_after_ms=None):
        """Change Kip's expression. idle (smile), thinking (eyes up,
        little "o" mouth, …), focused (level gaze, flat mouth), happy
        (closed happy eyes, big smile), concerned (wide eyes, slanted
        brows, frown). With revert_after_ms, she returns to idle
        after that long unless another expression took over."""
        if name not in ("idle", "thinking", "focused", "happy",
                        "concerned"):
            name = "idle"
        self._expression = name
        self._expr_gen += 1
        gen = self._expr_gen
        c = self.face
        f = self._face
        # Eyes: open ovals + glints by default; happy swaps in arcs.
        happy = name == "happy"
        c.itemconfigure(f["happy_l"], state="normal" if happy else "hidden")
        c.itemconfigure(f["happy_r"], state="normal" if happy else "hidden")
        open_state = "hidden" if happy else "normal"
        for key in ("eye_l", "eye_r", "glint_l", "glint_r"):
            c.itemconfigure(f[key], state=open_state)
        # Eye positions: up when thinking, down when focused, wide
        # when concerned.
        eye_y = {"idle": 0, "thinking": -2, "focused": 1,
                 "happy": 0, "concerned": -1}[name]
        eye_w = 8 if name == "concerned" else 8
        c.coords(f["eye_l"], 15, 17 + eye_y, 15 + eye_w, 25 + eye_y)
        c.coords(f["eye_r"], 31, 17 + eye_y, 31 + eye_w, 25 + eye_y)
        c.coords(f["glint_l"], 17, 18 + eye_y, 19, 20 + eye_y)
        c.coords(f["glint_r"], 33, 18 + eye_y, 35, 20 + eye_y)
        if name == "concerned":
            c.coords(f["eye_l"], 14, 16, 24, 26)
            c.coords(f["eye_r"], 30, 16, 40, 26)
            c.coords(f["glint_l"], 16, 17, 18, 19)
            c.coords(f["glint_r"], 32, 17, 34, 19)
        # Brows: raised when thinking/happy, level when focused,
        # slanted inward when concerned.
        brows = {
            "idle": ((14, 12, 22, 11), (32, 11, 40, 12)),
            "thinking": ((14, 10, 22, 9), (32, 9, 40, 10)),
            "focused": ((14, 13, 22, 13), (32, 13, 40, 13)),
            "happy": ((14, 10, 22, 9), (32, 9, 40, 10)),
            "concerned": ((14, 11, 22, 15), (32, 15, 40, 11)),
        }[name]
        c.coords(f["brow_l"], *brows[0])
        c.coords(f["brow_r"], *brows[1])
        # Mouth: smile (idle/happy), little "o" (thinking), flat
        # (focused), frown (concerned).
        c.itemconfigure(f["mouth"],
                        state="normal" if name in ("idle", "happy",
                                                   "concerned") else "hidden")
        c.itemconfigure(f["mouth_flat"],
                        state="normal" if name == "focused" else "hidden")
        c.itemconfigure(f["mouth_o"],
                        state="normal" if name == "thinking" else "hidden")
        if name == "happy":
            c.coords(f["mouth"], 17, 26, 35, 38)
            c.itemconfigure(f["mouth"], start=200, extent=140)
        elif name == "concerned":
            c.coords(f["mouth"], 19, 27, 33, 37)
            c.itemconfigure(f["mouth"], start=20, extent=140)
        else:
            c.coords(f["mouth"], 19, 27, 33, 37)
            c.itemconfigure(f["mouth"], start=200, extent=140)
        c.itemconfigure(f["dots"],
                        state="normal" if name == "thinking" else "hidden")
        if revert_after_ms:
            def _revert(gen=gen):
                if getattr(self, "_expr_gen", 0) == gen \
                        and self._expression != "idle":
                    self._set_expression("idle")
            self.root.after(revert_after_ms, _revert)

    def _append_output(self, text):
        self.output.configure(state="normal")
        self.output.insert("end", text.rstrip() + "\n")
        lines = self.output.get("1.0", "end").splitlines()
        if len(lines) > 200:  # cap: keep the last 200 lines
            self.output.delete("1.0", f"{len(lines) - 200}.0")
        self.output.configure(state="disabled")
        self.output.see("end")

    def _clear_ask_hint(self, _event=None):
        if self.ask_entry.get() == "Ask Kip, or type a number / all":
            self.ask_entry.delete(0, "end")

    # -- token -----------------------------------------------------------
    def _ensure_token(self):
        """Prompt once (masked) when no token is held. Returns the
        token, or None when the user cancels. Memory only."""
        if self.api.token:
            return self.api.token
        token = self.simpledialog.askstring(
            "Run token",
            "Enter the run token (kept in memory only, "
            "forgotten when the widget closes):",
            show="*")
        if token:
            self.api.token = token.strip()
            return self.api.token
        return None

    def _forget_token(self):
        self.api.token = None
        self._set_status("Run token forgotten — you will be asked again.")

    def _token_rejected(self):
        self.api.token = None
        self._set_dot(THEME["error"])
        self._set_expression("concerned")
        self._set_status("Token rejected — check the server token and retry.")

    # -- script list (the primary, failure-proof path) -------------------
    def _load_cache(self):
        """Last-known script list, or []. The cache holds script
        metadata only — never the token."""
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
        Puts the results on the queue; returns True on success."""
        status, data = self.api.request("GET", "/api/scripts")
        if status == 200 and isinstance(data, dict):
            self._queue.put(("scripts", data.get("scripts") or []))
            status2, data2 = self.api.request("GET", "/api/recents")
            if status2 == 200 and isinstance(data2, dict):
                self._queue.put(("recents", data2.get("recents") or {}))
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
            self._queue.put(("server_down", None))

        threading.Thread(target=_retry, daemon=True).start()

    def _refresh_list(self):
        """Manual refresh: same public endpoints, no token needed."""
        self._set_status("Refreshing list…")

        def _fetch():
            if not self._fetch_all():
                self._queue.put(("server_down", None))

        threading.Thread(target=_fetch, daemon=True).start()

    def _number_of(self, script_id):
        """Stable 1-based number of a script in the full (scan-order)
        list, or None. Numbers never change when pins reorder the
        display, so typing a number always runs the same script."""
        for i, s in enumerate(self.scripts):
            if s.get("id") == script_id:
                return i + 1
        return None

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
            self.list_label.configure(
                text=(f"{n} match(es) — Enter runs the top one"
                      if n else "No matches — Enter asks the router"))
        else:
            self._filter_top_raw = 0.0
            pinned = [s for s in self.scripts
                      if self._is_pinned(s.get("id", ""))]
            rest = [s for s in self.scripts
                    if not self._is_pinned(s.get("id", ""))]
            self.displayed_scripts = pinned + rest
            self.list_label.configure(text="Scripts — click a row "
                                           "to run it")
        self.selected_idx = 0
        self._render_list()

    def _render_list(self):
        for child in self.rows_frame.winfo_children():
            child.destroy()
        self._row_widgets = {}
        self._hover_sid = None
        if not self.displayed_scripts:
            label = self.tk.Label(
                self.rows_frame,
                text=("No scripts found."
                      if self._server_up else
                      "No scripts cached yet — start the server."),
                fg=THEME["muted"], bg=THEME["card_bg"],
                font=(THEME["font"], 9),
                wraplength=WIDTH - 60, justify="left")
            label.pack(fill="x", padx=8, pady=10)
            return
        for script in self.displayed_scripts:
            self._render_row(script)
        self._update_selection()

    def _render_row(self, script):
        sid = script.get("id", "")
        name = script.get("name", sid)
        number = self._number_of(sid)
        script["_number"] = number
        desc = script.get("description") or "—"
        row = self.tk.Frame(self.rows_frame, bg=ROW_BG,
                            highlightbackground=THEME["card_border"],
                            highlightthickness=1)
        row.pack(fill="x", padx=4, pady=3)
        top = self.tk.Frame(row, bg=ROW_BG)
        top.pack(fill="x", padx=6, pady=(4, 0))
        star = self.tk.Button(top, text="★" if self._is_pinned(sid) else "☆",
                              fg=THEME["star"] if self._is_pinned(sid)
                              else THEME["star_off"], bg=ROW_BG, bd=0,
                              font=(THEME["font"], 11),
                              activebackground=ROW_BG,
                              command=lambda s=script: self._on_pin_toggle(s))
        star.pack(side="left")
        name_label = self.tk.Label(top, text=f"{number}. {name}",
                                   fg=THEME["text"], bg=ROW_BG,
                                   font=(THEME["font"], 10, "bold"),
                                   anchor="w")
        name_label.pack(side="left", fill="x", expand=True)
        desc_label = self.tk.Label(row, text=desc, fg=THEME["muted"],
                                   bg=ROW_BG, font=(THEME["font"], 9),
                                   anchor="w", wraplength=WIDTH - 90,
                                   justify="left")
        desc_label.pack(fill="x", padx=6)
        bottom = self.tk.Frame(row, bg=ROW_BG)
        bottom.pack(fill="x", padx=6, pady=(0, 4))
        state_label = self.tk.Label(bottom, text=self._state_text(sid),
                                    fg=THEME["muted"], bg=ROW_BG,
                                    font=(THEME["font"], 9), anchor="w")
        state_label.pack(side="left", fill="x", expand=True)
        run_btn = self.ttk.Button(bottom, text="Run",
                                  style="Accent.TButton",
                                  command=lambda s=script: self._on_run(s))
        run_btn.pack(side="right")
        self._row_widgets[sid] = {"frame": row, "top": top,
                                  "labels": [name_label, desc_label,
                                             state_label],
                                  "bottom": bottom, "state": state_label,
                                  "star": star}
        # Clicking anywhere on the row (except the star / Run buttons)
        # selects it and runs it. Focus moves to the root so the digit
        # and arrow keys work straight after a click.
        for w in (row, top, name_label, desc_label, bottom, state_label):
            w.bind("<Button-1>",
                   lambda _e, s=script: self._on_row_click(s))
        # Hover tint (the Leave guard ignores moves between widgets
        # inside the same row, so it does not flicker).
        for w in (row, top, name_label, desc_label, bottom, state_label):
            w.bind("<Enter>", lambda _e, s=script: self._row_hover_in(s))
            w.bind("<Leave>",
                   lambda e, s=script: self._row_leave(s, e))

    def _on_row_click(self, script):
        self.root.focus_set()
        self._select_row(script.get("id", ""))
        self._on_run(script)

    # -- selection + keyboard -------------------------------------------
    def _select_row(self, script_id):
        for i, s in enumerate(self.displayed_scripts):
            if s.get("id") == script_id:
                self.selected_idx = i
                self._update_selection()
                return

    def _paint_row(self, sid, bg):
        """Set one row's background (frame, sub-frames, labels, star).
        Used by selection and hover so the two never fight."""
        widgets = self._row_widgets.get(sid)
        if not widgets:
            return
        widgets["frame"].configure(bg=bg)
        widgets["top"].configure(bg=bg)
        widgets["bottom"].configure(bg=bg)
        for label in widgets["labels"]:
            label.configure(bg=bg)
        widgets["star"].configure(bg=bg)

    def _row_hover_in(self, script):
        sid = script.get("id", "")
        if sid == self._hover_sid:
            return
        if self._hover_sid is not None:
            self._row_hover_out(self._hover_sid)
        self._hover_sid = sid
        if self.displayed_scripts \
                and self.displayed_scripts[self.selected_idx].get("id") \
                != sid:
            self._paint_row(sid, THEME["row_hover"])

    def _row_hover_out(self, sid):
        if self._hover_sid == sid:
            self._hover_sid = None
        if not self.displayed_scripts:
            return
        selected = self.displayed_scripts[self.selected_idx].get("id") \
            if self.displayed_scripts else None
        self._paint_row(sid, SELECT_BG if sid == selected else ROW_BG)

    def _row_leave(self, sid, event):
        """Leave guard: ignore the event when the pointer just moved
        to another widget inside the same row (each child fires its
        own Leave), so the hover tint does not flicker."""
        try:
            under = self.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            under = None
        widgets = self._row_widgets.get(sid)
        cur = under
        while cur is not None and widgets is not None:
            if cur is widgets["frame"]:
                return
            cur = getattr(cur, "master", None)
        self._row_hover_out(sid)

    def _update_selection(self):
        """Highlight the selected row and scroll it into view."""
        for i, script in enumerate(self.displayed_scripts):
            bg = SELECT_BG if i == self.selected_idx else ROW_BG
            self._paint_row(script.get("id", ""), bg)
        if not self.displayed_scripts:
            return
        self.root.update_idletasks()
        script = self.displayed_scripts[self.selected_idx]
        widgets = self._row_widgets.get(script.get("id", ""))
        if not widgets:
            return
        try:
            y = widgets["frame"].winfo_y()
            total = max(1, self.rows_frame.winfo_height()
                        - self.canvas.winfo_height())
            self.canvas.yview_moveto(max(0, min(1, (y - 10) / total)))
        except Exception:
            pass

    def _key_guard(self):
        """True when a global key handler should stand down: focus is
        in a dialog/viewer (another toplevel), or there is no focus."""
        focus = self.root.focus_get()
        if focus is None:
            return False
        try:
            if focus.winfo_toplevel() is not self.root:
                return True
        except Exception:
            return True
        return False

    def _on_arrow(self, delta):
        """Up/Down move the selection. Works from the ask box too —
        arrows never edit entry text, so there is no conflict."""
        if self._key_guard() or not self.displayed_scripts:
            return
        n = len(self.displayed_scripts)
        self.selected_idx = (self.selected_idx + delta) % n
        self._update_selection()

    def _on_root_return(self):
        """Enter outside the ask box runs the selected row. Inside the
        ask box the entry's own binding handles Enter; on a button the
        button handles it."""
        focus = self.root.focus_get()
        if focus is self.ask_entry \
                or isinstance(focus, (self.tk.Button, self.ttk.Button)) \
                or self._key_guard():
            return
        self._run_selected()

    def _run_selected(self):
        if not self.displayed_scripts:
            return
        script = self.displayed_scripts[self.selected_idx]
        self._on_run(script)

    def _on_digit_key(self, n):
        """Number keys 1-9 run that row (by stable full-list number),
        when the key was not typed into the ask box. A number that is
        not in the current view does nothing."""
        if self._key_guard() or self.root.focus_get() is self.ask_entry:
            return
        for script in self.displayed_scripts:
            if script.get("_number") == n:
                self._select_row(script.get("id", ""))
                self._on_run(script)
                return
        self._set_status(f"No row {n} in the current view.")

    # -- run tracking ----------------------------------------------------
    def _state_text(self, sid):
        """What a row shows: running…, the last result (check/cross +
        exit code + short output snippet) until the next action, else
        idle."""
        if sid in self._running:
            return "running…"
        res = self.last_results.get(sid)
        if res:
            mark = "✓" if res["ok"] else "✗"
            return f"{mark} {res['exit_code']} · {res['snippet']}"
        return "idle"

    def _refresh_row_state(self, sid):
        widgets = self._row_widgets.get(sid)
        if widgets is not None:
            widgets["state"].configure(text=self._state_text(sid))
            # Run-state colors: amber while running, green on success,
            # red on failure, muted when idle.
            if sid in self._running:
                fg = THEME["warn"]
            elif sid in self.last_results:
                fg = THEME["success"] if self.last_results[sid]["ok"] \
                    else THEME["error"]
            else:
                fg = THEME["muted"]
            widgets["state"].configure(fg=fg)

    def _set_running(self, sid):
        self._running.add(sid)
        self._set_expression("focused")
        self._refresh_row_state(sid)

    def _set_result(self, sid, ok, exit_code, stdout, stderr):
        self._running.discard(sid)
        snippet = ""
        for text in (stdout or "", stderr or ""):
            line = text.strip().splitlines()
            if line:
                snippet = line[0][:28]
                break
        if not snippet:
            snippet = "(no output)"
        self.last_results[sid] = {"ok": bool(ok), "exit_code": exit_code,
                                  "snippet": snippet}
        self._refresh_row_state(sid)

    def _clear_running(self, sid):
        """A run that never happened (cancelled, 401): stop showing
        "running…" but keep the last real result."""
        self._running.discard(sid)
        self._refresh_row_state(sid)

    # -- favourites -------------------------------------------------------
    def _on_pin_toggle(self, script):
        """Star toggle: pin/unpin through POST /api/pin (token-gated).
        The list re-renders with pinned rows on top."""
        sid = script.get("id", "")
        token = self._ensure_token()
        if not token:
            self._set_status("Pin cancelled — no token entered.")
            return
        pinned = not self._is_pinned(sid)

        def _pin():
            status, data = self.api.request(
                "POST", "/api/pin",
                {"script_id": sid, "pinned": pinned}, token=token,
                timeout=10)
            self._queue.put(("pin_result", sid, pinned, status, data))

        threading.Thread(target=_pin, daemon=True).start()

    # -- live filter -------------------------------------------------------
    def _apply_filter(self):
        """Live-filter the visible list as the user types. Numbers,
        "all", empty text, and the hint show the full list; anything
        else filters by fuzzy score, ranked by fuzzy x recents."""
        text = self.ask_entry.get().strip()
        if not text or text == "Ask Kip, or type a number / all" \
                or text.isdigit() or text.lower() == "all":
            if self._filter_text:
                self._filter_text = ""
                self._recompute_display()
            return
        if text == self._filter_text:
            return
        self._filter_text = text
        self._recompute_display()

    # -- running a script from the list ----------------------------------
    def _on_run(self, script):
        """Row click / Run button / keyboard: direct run through
        POST /api/run. Mutating scripts get the typed-plan dialog
        first. This path uses only the list + run endpoints — never
        the router, embeddings, or a model."""
        sid = script.get("id", "")
        name = script.get("name", sid)
        if script.get("risk") != "read-only":
            plan = {"script_id": sid, "name": name,
                    "why": "Selected from the script list",
                    "mutating": True, "args": []}
            self._show_plan_dialog(
                plan,
                lambda: self._run_now(script),
                lambda: self._set_status(f"Run cancelled: {name}"))
            return
        self._run_now(script)

    def _run_now(self, script):
        sid = script.get("id", "")
        name = script.get("name", sid)
        token = self._ensure_token()
        if not token:
            self._set_status("Run cancelled — no token entered.")
            return
        self._set_running(sid)
        self._set_dot(THEME["warn"])
        self._set_status(f"Running {name}…")

        def _run():
            status, data = self.api.request(
                "POST", "/api/run", {"name": sid}, token=token,
                timeout=RUN_TIMEOUT)
            self._queue.put(("run_result", sid, status, data))

        threading.Thread(target=_run, daemon=True).start()

    # -- ask box (convenience on top of the list) ------------------------
    def _on_ask(self):
        text = self.ask_entry.get().strip()
        if not text or text == "Ask Kip, or type a number / all":
            return
        # Numbered-list shortcuts, before the router: a number runs
        # that script, "all" runs every script in list order. Both use
        # the list path directly — no router, no model.
        if text.isdigit():
            n = int(text)
            if 1 <= n <= len(self.scripts):
                script = self.scripts[n - 1]
                self.answer_label.configure(
                    text=f"Running {n}. {script.get('name', '')}…")
                self._on_run(script)
            else:
                self.answer_label.configure(
                    text=f"No script {n} — the list has "
                         f"{len(self.scripts)} script(s).")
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
            self.answer_label.configure(
                text=f"Running {script.get('name', '')} "
                     f"(fuzzy {self._filter_top_raw:.2f})…")
            self._on_run(script)
            return
        token = self._ensure_token()
        if not token:
            self._set_status("Ask cancelled — no token entered.")
            return
        self.answer_label.configure(text="Thinking…")
        self._set_dot(THEME["warn"])
        self._set_expression("thinking")

        def _ask():
            status, data = self.api.request(
                "POST", "/api/ask", {"text": text}, token=token,
                timeout=ASK_TIMEOUT)
            self._queue.put(("ask_result", status, data))

        threading.Thread(target=_ask, daemon=True).start()

    def _on_run_all(self):
        """Run every script in list order, one at a time, logging each.
        Running everything is a big mutating action, so one
        confirmation first lists exactly what will run. The batch
        stops on the first error — a failed script means the rest do
        not run."""
        if not self.scripts:
            self.answer_label.configure(text="No scripts to run.")
            return
        token = self._ensure_token()
        if not token:
            self._set_status("Run cancelled — no token entered.")
            return
        lines = [f"{i + 1}. {s.get('name', s.get('id', ''))}"
                 for i, s in enumerate(self.scripts)]
        if not self.messagebox.askyesno(
                "Run ALL scripts?",
                "This runs every script in list order, one at a time, "
                "and stops on the first error:\n\n"
                + "\n".join(lines)
                + "\n\nOnly proceed if you really mean all of them."):
            self._set_status("Run-all cancelled.")
            return
        self.answer_label.configure(
            text=f"Running all {len(self.scripts)} scripts, one at a time…")
        self._set_status("Running all scripts…")
        scripts = list(self.scripts)

        def _run_all():
            for i, script in enumerate(scripts):
                sid = script.get("id", "")
                status, data = self.api.request(
                    "POST", "/api/run", {"name": sid}, token=token,
                    timeout=RUN_TIMEOUT)
                self._queue.put(("run_result", sid, status, data))
                ok = status == 200 and isinstance(data, dict) \
                    and data.get("ok") is True
                if not ok:
                    self._queue.put(("run_all_done", i + 1, len(scripts),
                                     True, script.get("name", sid)))
                    return
                time.sleep(0.5)
            self._queue.put(("run_all_done", len(scripts), len(scripts),
                             False, ""))

        threading.Thread(target=_run_all, daemon=True).start()

    # -- typed-plan confirmation ------------------------------------------
    def _show_plan_dialog(self, plan, on_yes, on_no):
        """Confirmation as a typed plan: the dialog shows exactly
        {script_id, name, why, mutating, args} plus a View option.
        The plan's "why" is text to display only, and args is always
        empty — LLM text never becomes a command line; the run
        executes only plan["script_id"] through the allowlisted run
        endpoint."""
        tk = self.tk
        dlg = tk.Toplevel(self.root)
        dlg.title("Run script?")
        dlg.geometry("320x250")
        dlg.configure(bg=THEME["body_bg"])
        dlg.transient(self.root)
        dlg.resizable(False, False)
        name = tk.Label(dlg, text=plan.get("name", plan.get("script_id", "")),
                        font=(THEME["font"], 11, "bold"), anchor="w",
                        bg=THEME["body_bg"], fg=THEME["text"],
                        wraplength=300, justify="left")
        name.pack(fill="x", padx=12, pady=(10, 2))
        why = tk.Label(dlg, text=f"Why: {plan.get('why', '')}",
                       font=(THEME["font"], 9), anchor="w",
                       bg=THEME["body_bg"], fg=THEME["text"],
                       wraplength=300, justify="left")
        why.pack(fill="x", padx=12, pady=2)
        mutating = tk.Label(
            dlg,
            text=("Changes things: Yes — this script is mutating."
                  if plan.get("mutating") else
                  "Changes things: No — this script is read-only."),
            font=(THEME["font"], 9), anchor="w", wraplength=300,
            bg=THEME["body_bg"],
            fg=THEME["warn"] if plan.get("mutating") else THEME["success"],
            justify="left")
        mutating.pack(fill="x", padx=12, pady=2)
        args = tk.Label(dlg, text="Arguments: none",
                        font=(THEME["font"], 9), anchor="w",
                        bg=THEME["body_bg"], fg=THEME["text"])
        args.pack(fill="x", padx=12, pady=2)
        note = tk.Label(dlg, text="Only the script above will run.",
                        font=(THEME["font"], 9), fg=THEME["muted"],
                        bg=THEME["body_bg"], anchor="w")
        note.pack(fill="x", padx=12, pady=(2, 8))
        btns = tk.Frame(dlg, bg=THEME["body_bg"])
        btns.pack(fill="x", padx=12, pady=(0, 10))
        self.ttk.Button(btns, text="Cancel",
                        command=lambda: self._plan_cancel(on_no)).pack(
                            side="right")
        self.ttk.Button(btns, text="Run", style="Accent.TButton",
                        command=lambda: self._plan_accept(on_yes)).pack(
                            side="right", padx=(0, 6))
        self.ttk.Button(btns, text="View",
                        command=lambda: self._plan_view(plan)).pack(
                            side="right", padx=(0, 6))
        self._plan_ctx = {"plan": plan, "on_yes": on_yes, "on_no": on_no,
                          "dialog": dlg}
        dlg.protocol("WM_DELETE_WINDOW",
                     lambda: self._plan_cancel(on_no))
        dlg.grab_set()
        dlg.focus_set()

    def _plan_accept(self, on_yes):
        ctx = self._plan_ctx
        self._plan_ctx = None
        if ctx is not None and ctx["dialog"].winfo_exists():
            ctx["dialog"].destroy()
        on_yes()

    def _plan_cancel(self, on_no):
        ctx = self._plan_ctx
        self._plan_ctx = None
        if ctx is not None and ctx["dialog"].winfo_exists():
            ctx["dialog"].destroy()
        on_no()

    def _plan_view(self, plan):
        """Fetch the script content (public GET) and show it read-only
        in a viewer with Run / Close. The dialog's grab moves to the
        viewer while it is open, then back to the dialog."""
        ctx = self._plan_ctx
        if ctx is None:
            return
        ctx["dialog"].grab_release()

        def _fetch():
            status, data = self.api.request(
                "GET", "/api/script?name=" + urllib.parse.quote(
                    plan.get("script_id", ""), safe=""), timeout=10)
            content = ""
            if status == 200 and isinstance(data, dict):
                content = data.get("content", "")
            elif isinstance(data, str):
                content = data
            self._queue.put(("script_content", content))

        threading.Thread(target=_fetch, daemon=True).start()

    def _open_script_viewer(self, content):
        ctx = self._plan_ctx
        if ctx is None:
            return
        tk = self.tk
        plan = ctx["plan"]
        viewer = tk.Toplevel(self.root)
        viewer.title(f"View — {plan.get('name', '')}")
        viewer.geometry("420x360")
        viewer.configure(bg=THEME["body_bg"])
        viewer.transient(self.root)
        text = self.scrolledtext.ScrolledText(
            viewer, font=(THEME["font_mono"], 9),
            bg=THEME["output_bg"], fg=THEME["output_fg"],
            relief="flat", highlightthickness=0)
        text.pack(fill="both", expand=True, padx=8, pady=8)
        text.insert("1.0", content or "(could not load the script)")
        text.configure(state="disabled")
        btns = tk.Frame(viewer, bg=THEME["body_bg"])
        btns.pack(fill="x", padx=8, pady=(0, 8))
        self.ttk.Button(btns, text="Close",
                        command=lambda: self._viewer_close(viewer)).pack(
                            side="right")
        self.ttk.Button(btns, text="Run this script",
                        style="Accent.TButton",
                        command=lambda: self._viewer_run(viewer)).pack(
                            side="right", padx=(0, 6))
        viewer.protocol("WM_DELETE_WINDOW",
                        lambda: self._viewer_close(viewer))
        viewer.grab_set()
        viewer.focus_set()

    def _viewer_close(self, viewer):
        ctx = self._plan_ctx
        viewer.destroy()
        if ctx is not None and ctx["dialog"].winfo_exists():
            ctx["dialog"].grab_set()
            ctx["dialog"].focus_set()

    def _viewer_run(self, viewer):
        ctx = self._plan_ctx
        viewer.destroy()
        if ctx is None:
            return
        on_yes = ctx["on_yes"]
        self._plan_ctx = None
        if ctx["dialog"].winfo_exists():
            ctx["dialog"].destroy()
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
            self.answer_label.configure(text="Token missing — ask again.")
            return
        self._set_status("Confirming…")

        def _confirm():
            status, data = self.api.request(
                "POST", "/api/confirm", {"run_id": run_id, "yes": yes},
                token=token, timeout=RUN_TIMEOUT)
            self._queue.put(("confirm_result", status, data))

        threading.Thread(target=_confirm, daemon=True).start()

    # -- queue drain (runs on the Tk thread) ------------------------------
    def _drain_queue(self):
        try:
            while True:
                event = self._queue.get_nowait()
                kind = event[0]
                if kind == "scripts":
                    self.scripts = event[1]
                    self.list_stale = False
                    self._server_up = True
                    self._set_dot(THEME["success"])
                    self._set_expression("idle")
                    self._set_status(
                        f"Server OK — {len(self.scripts)} script(s).")
                    self._save_cache()
                    self._recompute_display()
                elif kind == "recents":
                    self.recents = event[1] if isinstance(event[1], dict) \
                        else {}
                    self._recompute_display()
                elif kind == "server_down":
                    self._server_up = False
                    self._set_dot(THEME["error"])
                    self._set_expression("concerned")
                    if self.scripts:
                        self.list_stale = True
                        self._set_status("Server offline — showing "
                                         "last-known list (stale).")
                    else:
                        self._set_status("Server not running — start "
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
                    self._handle_run_result(
                        (data or {}).get("script_id", "") if isinstance(data, dict)
                        else "", status, data)
                elif kind == "pin_result":
                    _k, sid, pinned, status, data = event
                    if status == 200:
                        entry = self.recents.get(sid) or {}
                        entry["pinned"] = pinned
                        self.recents[sid] = entry
                        self._recompute_display()
                        self._set_status(
                            f"{'Pinned' if pinned else 'Unpinned'} "
                            f"{self._name_of(sid)}.")
                    elif status == 401:
                        self._queue.put(("token_rejected",))
                    else:
                        self._set_status("Pin failed — server error.")
                elif kind == "script_content":
                    self._open_script_viewer(event[1])
                elif kind == "run_all_done":
                    _k, done, total, stopped, failed_name = event
                    status = THEME["success"] if self._server_up else THEME["error"]
                    self._set_dot(status)
                    if stopped:
                        self._set_status(
                            f"Stopped after {done} of {total} — "
                            f"{failed_name} failed.")
                        self.answer_label.configure(
                            text=f"Stopped on {failed_name} — the rest "
                                 "did not run.")
                        self._set_expression("concerned",
                                             revert_after_ms=4000)
                    else:
                        self._set_status(
                            f"Finished running all {total} script(s).")
                        self.answer_label.configure(
                            text=f"Ran all {total} scripts — see the list "
                                 "and output for each result.")
                        self._set_expression("happy", revert_after_ms=4000)
                elif kind == "token_rejected":
                    self._token_rejected()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_queue)

    def _name_of(self, sid):
        for s in self.scripts:
            if s.get("id") == sid:
                return s.get("name", sid)
        return sid

    def _handle_run_result(self, sid, status, data):
        self._set_dot(THEME["success"] if self._server_up else THEME["error"])
        if status is None:
            self._clear_running(sid)
            self._set_status("Server not reachable.")
            self._append_output("Could not reach the server: "
                                f"{data}")
            return
        if status == 401:
            self._queue.put(("token_rejected",))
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
            self._set_status(f"Done — exit {exit_code} in {elapsed} s.")
            self._set_expression("happy", revert_after_ms=4000)
        else:
            self._set_status(f"Failed — exit {exit_code} "
                             f"in {elapsed} s.")
            self._set_expression("concerned", revert_after_ms=4000)
        out = run.get("stdout") or ""
        err = run.get("stderr") or ""
        text = out if out else "(no stdout)"
        if err:
            text += "\n--- stderr ---\n" + err
        self._append_output(text)

    def _handle_ask_result(self, status, data):
        self._set_dot(THEME["success"] if self._server_up else THEME["error"])
        if status is None:
            self.answer_label.configure(text="Server not reachable.")
            self._set_status("Server not reachable.")
            self._set_expression("concerned")
            return
        if status == 401:
            self._queue.put(("token_rejected",))
            self.answer_label.configure(text="")
            return
        if not isinstance(data, dict):
            self.answer_label.configure(text="Unexpected server reply.")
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
                    parts.append(f"{num}. {name}" if num else name)
                self.answer_label.configure(
                    text=f"{data.get('reply', '')} Type the number to run "
                         "it: " + " or ".join(parts))
            else:
                self.answer_label.configure(
                    text=f"{data.get('reply', '')} Type a script number "
                         f"(1–{n}) from the list below, or reword it.")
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
        self.answer_label.configure(text=data.get("reply", ""))


def main(argv=None):
    import tkinter as tk

    parser = argparse.ArgumentParser(description="KeepTheScriptFlow widget")
    parser.add_argument("--self-test", action="store_true",
                        help="open the window, close after ~1.5 s, exit 0")
    args = parser.parse_args(argv)
    root = tk.Tk()
    app = WidgetApp(root)
    if args.self_test:
        # Close through _quit (not root.destroy) so the position-save
        # path is exercised too.
        root.after(1500, app._quit)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
