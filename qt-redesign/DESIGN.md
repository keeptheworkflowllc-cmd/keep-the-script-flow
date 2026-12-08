# Kip widget -- PySide6/Qt redesign (DESIGN.md)

Design lane only. VM only; nothing here deploys. Source of truth:
`widget.pyw` (1,870 lines, read in full) and `server.py`. The server
API is unchanged; only the widget is rebuilt. ASCII only.

Grounding corrections to the brief (verified by grep):
- There is NO `GET /api/status` in `server.py`. do_GET serves `/`,
  `/api/scripts`, `/api/recents`, `/api/activity`, `/api/script`.
  Do not call it; the Qt widget must not invent it.
- Base URL is the literal `http://127.0.0.1:8422` (the `SERVER`
  constant), not `http://localhost:8422`. Keep the literal.
- `GET /api/activity` exists server-side but `widget.pyw` NEVER calls
  it (the web page polls it every ~2 s). See section 7.

## 1. Behavior inventory (must preserve exactly)

Server calls (all JSON; Bearer token on every POST, never in a URL):
- `GET /api/scripts` (public): `{scripts: [{id, name, folder, size, modified, description, extension, path, risk, aliases, examples}]}`. `id` is `<label>/<rel path>`. `risk` is `read-only` only with a `# ktsf: read-only` header marker (REM/`::` equivalent); anything else is `mutating` (fail closed).
- `GET /api/recents` (public): `{recents: {id: {runs, last_run, pinned}}}`.
- `GET /api/script?name=<id>` (public, URL-quoted): `{content, ...}`, capped at 200,000 chars. Read-only view.
- `POST /api/run {"name": "<id>"}` (token): `{ok, name, exit_code, timed_out, elapsed_s, stdout, stderr}`; each stream capped at 8,000 chars. Timeout: widget 330 s, server 300 s.
- `POST /api/ask {"text": "..."}` (token, 300 s): `{ok, matched, method, confidence, candidates, reply}` plus on a match `plan {script_id, name, why, mutating, args: []}`; mutating match adds `pending: true, run_id, name, description`. Read-only match auto-runs, returns `run: {...}`. `method`: keyword/fuzzy/embedding/llm/clarification. `args` always empty; LLM text is only the displayed `why`, never a command line.
- `POST /api/confirm {"run_id": "...", "yes": bool}` (token): yes runs it; no returns `{cancelled: true}`; expired returns 410, nothing runs. Pending expires 60 s after creation (`confirm_timeout_seconds`, default 60). Widget posts the answer EITHER WAY so the server logs it.
- `POST /api/pin {"script_id": "...", "pinned": bool}` (token): 200 updates local recents and re-renders; 401 clears the token.

List (primary, failure-proof path; works with no router/LLM): every script is a row -- star, stable scan-order number + name (bold), one-line description (or "--"), state line, Run button. Clicking anywhere on a row (except star/Run) selects and runs it. Numbers are 1-based scan order and NEVER change when pins reorder the display. No filter: pinned first (scan order within each group), then the rest; with a filter: fuzzy-ranked (below). Read-only rows run at once; mutating rows show the plan dialog first. Row state: `running...` while running; else last result `OK <exit> . <snippet>` / `X <exit> . <snippet>` until the next action, else `idle`. Snippet = first non-empty line of stdout, else stderr, truncated to 28 chars, or `(no output)`. Colors: amber running, green success, red failure, muted idle.

Ask box. Placeholder `Ask Kip, or type a number / all` (cleared on focus). Checks in `_on_ask`, in order: (1) digits: run `scripts[n-1]` if 1..len, else `No script n -- the list has N script(s).`; (2) `all` (case-insensitive): run-all; (3) live-filter top match: filter active, rows shown, top raw fuzzy >= 0.6 -> run the SELECTED row (selection resets to top on every filter change, so this is the top match unless the user arrowed away; mutating still confirms first); (4) otherwise `POST /api/ask`. No match shows server `reply` plus a pointer at the list: with candidates, `Type the number to run it: 3. name or 5. name`; without, `Type a script number (1-N) from the list below, or reword it.`

Live filter: typing filters by fuzzy score (difflib ratio, substring, acronym initials -- same formula as `server.py`, keep in sync). Candidate texts: name, stem words, description, aliases, examples. Show at raw >= 0.3; rank by effective = raw * (1 + log10(1 + runs)). Numbers, `all`, empty text, placeholder show the full list. Label becomes `N match(es) -- Enter runs the top one`, or `No matches -- Enter asks the router`.

Run-all: token first, then ONE confirmation listing exactly what will run (`1. name` per script, list order) plus `stops on the first error`. On Yes, run sequentially via `POST /api/run`, 0.5 s pause between runs, stop on the first non-OK (status != 200 or `ok` is not True). No per-script dialogs follow; the one confirmation covers the batch (including mutating scripts). End: `Finished running all N` / `Stopped after k of N -- <name> failed.`

Confirmation (typed plan): dialog shows name, `Why: <why>`, `Changes things: Yes/No`, `Arguments: none`, `Only the script above will run.` Buttons Run / View / Cancel. View fetches `GET /api/script?name=<id>` and opens a read-only mono viewer (420x360) with `Run this script` / Close; closing the viewer returns focus/grab to the dialog. Router path: plan comes from the server, Yes/No goes through `POST /api/confirm` (not a direct run). Closing the dialog (X) = Cancel = No.

Keyboard: digits 1-9 run that stable-numbered row when focus is NOT in the ask box or a dialog; Up/Down move the selection (wraps); Enter runs the selected row when focus is outside the ask box and buttons; Enter inside the ask box is `_on_ask`; arrows work from the ask box too. Dialogs own their keys (global handlers stand down when focus is in another top-level window).

Recents/pins: star toggles pin via `POST /api/pin` (token required); on 200, update local recents and re-render pinned-first. Ranking boost is recents only: effective = raw * (1 + log10(1 + runs)); a raw score below 0.6 can never become an auto-run match by being popular.

Run tracking / output: scrollable mono console under the list, capped at 200 lines, shows stdout (or `(no stdout)`) plus `--- stderr ---` + stderr per run. Status label narrates each step. Header status dot: green OK, amber running/thinking, red error/offline.

Token: masked prompt (`show="*"`, Qt: `QLineEdit.Password`) on first use, kept in MEMORY ONLY for the session, sent only as `Authorization: Bearer`, never in a URL, log, or file. `Forget token` button clears it. A 401 clears it, shows the concerned face, and re-prompts on next use. GETs need no token.

Startup / offline: show the cached list from `widget-scripts-cache.json` (metadata only, never the token) marked stale with `Server offline -- showing last-known list.`; retry the server in the background for ~30 s at 2 s intervals; if it never answers, `Server not running -- start KeepTheScriptFlow.` Manual Refresh re-fetches scripts + recents. Position persists in `widget-position.json`, clamped to the virtual screen, default top-right (x = screen width - 360, y = 60). `--self-test`: open, close after ~1.5 s, exit 0.

## 2. Layout (340 x 500 frameless, always on top, 95% opacity)

```
+--------------------------------------------------+
| [Kip 48px] Kip                    [menu] [X]     |
|            KeepTheScriptFlow   (dot: status)     |  header, drag handle
+--------------------------------------------------+
| +----------------------------------------------+ |
| | Ask Kip, or type a number / all       [Ask]  | |
| | <Kip's reply / thinking / hint, wraps>       | |  bubble
| +----------------------------------------------+ |
| Scripts -- click a row to run it                 |
| +----------------------------------------------+ |
| | * 1. Check-LaptopHealth.ps1            [Run] | |
| |   Checks laptop health...  OK 0 . hello...   | |  scrollable list
| | * 2. ...                                     | |
| +----------------------------------------------+ |
| Output                                           |
| +----------------------------------------------+ |
| | mono console, dark, last run output...       | |
| +----------------------------------------------+ |
| <status line>                 [Forget] [Refresh] |
+--------------------------------------------------+
```

Header (56 px): Kip face left, name + subtitle, status dot at the
face's lower-right, menu button (Hide / Quit), X (Quit). The whole
header is the drag handle. Ask bubble: QLineEdit + Ask button, reply
label below inside the same bubble. List: QScrollArea of row cards
(QFrame, 1 px border, 8 px radius). Console: read-only QPlainTextEdit,
7 lines tall. Footer: status QLabel (expanding) + Forget token +
Refresh buttons. Window: frameless (`Qt.FramelessWindowHint`,
`Qt.WindowStaysOnTopHint`), rounded 18 px corners via mask or
translucent background + rounded stylesheet.

## 3. Screens / states

- Idle: idle smile, green dot, `Server OK -- N script(s).`
- Thinking (ask in flight): thinking face, amber dot, `Thinking...`
- Focused/running: focused face, amber dot, `Running <name>...`,
  row shows `running...`
- Happy/success: happy face, reverts to idle after 4 s;
  `Done -- exit 0 in 1.2 s.` Run-all success: happy 4 s.
- Concerned/error: concerned face; run failure reverts after 4 s;
  run-all stop stays concerned 4 s with `Stopped after k of N...`;
  server-down and token-rejected are persistent concerned + red dot.
- Server-down: cached list shown, stale banner in the status line,
  `No scripts cached yet -- start the server.` when empty.
- Confirmation-plan dialog: modal QDialog, plan fields + Run/View/
  Cancel; View opens the read-only viewer dialog on top.
- Run-all confirmation: modal dialog listing the numbered scripts
  verbatim; Yes proceeds, No cancels, no per-script popups after.
- Token-entry state: modal dialog, QLineEdit with EchoMode Password,
  `Run token` title, text noting memory-only; Cancel aborts the
  pending run/ask/pin with a status note.

## 4. Theme tokens (Fluent-style blue, Segoe UI)

Palette (hex, from the Tkinter THEME, deepened for Fluent):
header/primary #1E40AF; header hover #3B82F6; accent (Run, focus ring)
#2563EB; accent pressed #1D4ED8; body bg #EAF2FB; card #FFFFFF; card
border #D7E3F4; text #0F2A4A; muted #64748B; text on dark #FFFFFF;
subtle on dark #BFDBFE; bubble #DBEAFE; bubble text #1E3A5F; success
#16A34A; error #DC2626; warning #D97706; console bg #0F2A4A; console
fg #DBEAFE; Kip face #93C5FD; face outline #1E40AF; face dark #0F2A4A;
cheek #60A5FA; selection tint #DBEAFE; row hover #EFF6FF; star on
#F59E0B; star off #94A3B8; disabled bg #E2E8F0; disabled fg #94A3B8.
Type (Segoe UI; system sans fallback on the VM): Kip name 14 pt bold;
row name 10 pt bold; ask entry 10 pt; body/labels/buttons 9 pt;
console Consolas 9 pt (monospace fallback); dialog title 11 pt bold.
Spacing (px): 4 / 6 / 8 / 12. Page padding 8; row padding 6 horiz,
4 vert; row gap 3; bubble inner padding 6; header height 56.
Radii: window 18 px; cards/bubble 8 px; buttons 6 px; console 6 px.
Shadow: `QGraphicsDropShadowEffect`, blur 24, offset (0, 8), black
25%. Buttons: flat, 1 px border, hover tint #E0EBF9, accent button
white bold text on #2563EB, pressed #1D4ED8. Focus ring: 2 px #2563EB.

## 5. Kip drawing -- QPainter custom widget (chosen)

Pick QPainter over SVG. Reasons: (1) parity -- the Tkinter face is
already canvas primitives, so a QPainter port is a direct translation
with no new assets; (2) expressions are state, not files -- moving a
brow or swapping a mouth is a repaint, while SVG would need five
separate files or runtime DOM edits; (3) no extra dependency (QtSvg
is a separate module; QPainter ships in QtWidgets); (4) crisp at any
DPI, no raster icon to ship. One `KipFace(QWidget)` with
`setExpression(name)` and a 4 s revert timer, painting at ~60x48
logical px, device-pixel-ratio aware.
Expressions as drawable features (same parts as Tkinter: tuft arc,
face oval, cheeks, brows, eyes + glints, mouth variants, "..." dots):
- Idle smile: eyes open ovals + white glints, level brows, smile arc
  (start 200, extent 140), cheeks visible.
- Thinking: eyes shifted up 2 px, brows raised, little "o" mouth,
  "..." dots at the top-left of the canvas.
- Focused: level gaze (eyes down 1 px), flat level brows, flat-line
  mouth, no dots.
- Happy: closed happy eyes (upward arcs ^^), brows raised, bigger
  smile arc (wider box), cheeks slightly larger/brighter.
- Concerned: eyes wider (10 px boxes), brows slanted inward (inner
  ends down), frown arc (start 20, extent 140).
Keep the status dot as a separate small painted circle at the face's
lower-right, driven by server state, not by expression.

## 6. Tray / hotkey approach

Tray: `QSystemTrayIcon` with `QIcon("kip.ico")` (file already exists
next to the widget; reuse it, do not redraw). Tooltip
`Kip - KeepTheScriptFlow`. Left-click (`Trigger`) toggles show/hide;
double-click same; right-click (`Context`) opens a QMenu with
Show/Hide (label follows state) and Quit.
`QApplication.setQuitOnLastWindowClosed(False)` so hiding the window
does not exit. On quit, hide the tray icon first.
Hotkeys (Windows only, background QThread, same as Tkinter): Win32
`RegisterHotKey` via ctypes, Ctrl+Alt+K (id 1, VK 0x4B) and
Ctrl+Alt+J (id 2, VK 0x4A), `MOD_CONTROL | MOD_ALT` (0x0002|0x0001),
message loop on a message-only window, toggle posted to the Qt thread
via a signal. THE CORRECT IMPORT -- the old Tkinter bug was using
`ctypes.wintypes.MSG()` without importing the submodule:
```python
import ctypes
import ctypes.wintypes  # REQUIRED: plain `import ctypes` does NOT
                         # import ctypes.wintypes; MSG/HWND/etc. live here.
```
Build lane: keep both import lines at module top, and add a VM test
that asserts `ctypes.wintypes.MSG` is importable/resolvable without
Windows (structure definition only; no Win32 calls off Windows).
On non-Windows the hotkey/tray-registration code must stay inert
(guarded by `os.name == "nt"`), same as the Tkinter version.

## 7. Identical vs changed; drops / changes recommended

Identical (behavior): every endpoint, payload, timeout, fuzzy formula
and thresholds (0.3 show / 0.6 accept), stable numbering, pin order,
plan dialog contents and View flow, run-all list + stop-on-first-error,
token memory-only rule, cache/position files and names, keyboard map,
row state text and snippet rule, 200-line console cap, 60 s confirm
expiry handling, 401 clears token.
Changed (look only): Tkinter/clam styling -> Fluent Qt styling and
theme tokens above; canvas face -> QPainter face; Tk dialogs ->
QDialog/QMessageBox; ttk buttons -> QPushButton; tray via
QSystemTrayIcon instead of raw Shell_NotifyIconW (hotkeys stay raw
Win32; Qt has no global-hotkey API).
Recommended changes (behavior, small, with reason):
1. Poll `GET /api/activity` every 2 s (public, read-only) and let it
   drive Kip's face/status when the widget itself is idle -- the server
   already tracks running/waiting/done/error, the web page already
   uses it, and the Tkinter widget is the only client that ignores
   it. Local run/ask state still wins while a run is in flight.
2. Drop nothing else. Do NOT drop the offline cache, the list-first
   path, or the run-all confirmation; all three are the safety net.
3. Keep the 0.5 s pause between run-all steps (server-side logging
   order) and the 4 s happy/concerned revert timers.
Note: `_on_ask`'s fuzzy branch runs the SELECTED row, not literally
the top row -- preserve that (selection resets to top on filter
change, so they agree unless the user arrowed).

## 8. File / module plan (single file `widget_qt.py`) + verification

Sections in order:
1. Header docstring + imports (`sys, os, json, math, re, difflib, threading, time`, `urllib`, PySide6 QtWidgets/QtCore/QtGui, `ctypes`, `ctypes.wintypes`).
2. Constants: `SERVER = "http://127.0.0.1:8422"`, sizes (340x500), timeouts (ASK 300, RUN 330), `FUZZY_ACCEPT = 0.6`, `FUZZY_SHOW = 0.3`, retry (30 s / 2 s), file names (`widget-position.json`, `widget-scripts-cache.json`).
3. `THEME` dict (section 4) + `build_stylesheet()`.
4. Fuzzy helpers: `_normalize`, `_stem_words`, `_fuzzy_candidate_score`, `_fuzzy_scores` (verbatim port).
5. `Api`: `request(method, path, body, token, timeout)` -> `(status, data)`; Bearer header only when a token is passed.
6. `KipFace(QWidget)`: QPainter face + `set_expression(name, revert_after_ms=None)` + status-dot setter.
7. Dialogs: `PlanDialog` (typed plan + View), `ScriptViewer` (read-only mono + Run/Close), `TokenDialog` (masked entry), `RunAllDialog` (numbered list + Yes/No).
8. `ScriptRow(QFrame)`: star, number+name, description, state line, Run button; hover/selection painting; click-to-run.
9. `WidgetWindow`: header/drag, ask bubble, list (QScrollArea), console (QPlainTextEdit), footer; position load/save; selection + keyboard (`keyPressEvent`, focus guards); live filter; `_on_run`, `_run_now`, `_on_ask`, `_on_run_all`, `_confirm_pending`/`_confirm_answer`, `_on_pin_toggle`; worker threads post results via `QObject` signals (never touch widgets from a worker thread); slots replace the Tk queue drain.
10. `TrayManager`: QSystemTrayIcon + menu + toggle; `HotkeyThread(QThread)`: Win32 RegisterHotKey loop (Windows only), emits `toggleRequested`.
11. `main()`: `QApplication`, `--self-test` (show, `QTimer.singleShot` 1500 ms quit, exit 0), `setQuitOnLastWindowClosed(False)`.
Headless verification (VM): install PySide6 in a venv; `QT_QPA_PLATFORM=offscreen python3 widget_qt.py --self-test` must exit 0; an offscreen test script (mirror of `test/widget-list-check.py`) against a local test server must check: 4 scripts load, 4 numbered rows render, cache + position files written, `1` runs script 1 (plan dialog, accepted), `9` out of range, `2` runs script 2, typing `helo` filters to one row and Enter runs it (row shows check + exit + snippet), arrow Down + Enter runs the selected row, star pins to top / unpins to scan order, plan View shows content and Cancel closes it, `all` stops after the first failing script, clarification points at the numbered list, and `ctypes.wintypes.MSG` resolves at import time. Windows-only checks (hotkeys, tray icon, drag, rounded corners) are laptop-only.

## Open items (could not be determined from reading widget.pyw)

- `GET /api/status` (named in the brief) does not exist server-side;
  confirmed absent. No other endpoint gaps found.
- Whether the laptop's `kip.ico` renders acceptably at 16x16 tray
  size is unverifiable on the VM; check visually on the laptop.
- Exact Fluent elevation/shadow rendering is a laptop visual check;
  offscreen tests can only assert geometry, not look.
