#!/usr/bin/env python3
"""VM test for the PySide6/Qt Kip widget (widget_qt.py).

Runs, in order:
  1. widget_qt.py --self-test as a subprocess (48 headless checks).
  2. An offscreen window-construct probe (generated into /tmp, never
     into the project dir): imports widget_qt.py BY PATH, builds the
     real main window offscreen, shows it, asserts visibility, and
     asserts the tray/hotkey paths stay inert offscreen.
  3. A fake-server integration check: a stdlib http.server fake on
     127.0.0.1:8422 serves canned /api/scripts, /api/ask and
     /api/activity; the probe builds the window and asserts the canned
     script names appear in the window's list widget.
  4. Offscreen RSS (peak ru_maxrss) of the probe that constructs the
     real window.

Run from anywhere:  python3 test/qt-test.py
Exit 0 = all checks pass.

ASCII only. Stdlib only in this file; the generated probe imports
PySide6. No token anywhere. Never reads widget_qt.py source.
"""
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
WIDGET = HERE / "widget_qt.py"
SELF_TEST_CMD = [sys.executable, "widget_qt.py", "--self-test"]
EXPECTED_SELF_TEST_PASSES = 48

PYPATH = "/home/hatch/.local/lib/python3.12/site-packages"
QTFIX = "/home/hatch/.local/lib/qtfix"
FAKE_PORT = 8422
FAKE_BASE = "http://127.0.0.1:8422"

# Canned scripts served by the fake server. Names are distinctive so
# the probe can assert they appear in the window's list.
FAKE_SCRIPTS = [
    {
        "id": "test/alpha-hello.ps1",
        "name": "Alpha Hello Script",
        "folder": "test",
        "size": 120,
        "modified": "2026-12-08T00:00:00",
        "description": "Says hello from the fake server",
        "extension": ".ps1",
        "path": "test/alpha-hello.ps1",
        "risk": "read-only",
        "aliases": ["hello", "greet"],
        "examples": ["say hello"],
    },
    {
        "id": "test/beta-check.ps1",
        "name": "Beta Check Script",
        "folder": "test",
        "size": 140,
        "modified": "2026-12-08T00:00:00",
        "description": "Checks laptop health (fake)",
        "extension": ".ps1",
        "path": "test/beta-check.ps1",
        "risk": "mutating",
        "aliases": ["check", "health"],
        "examples": ["check the laptop"],
    },
    {
        "id": "test/gamma-fail.cmd",
        "name": "Gamma Fail Script",
        "folder": "test",
        "size": 110,
        "modified": "2026-12-08T00:00:00",
        "description": "Always fails (fake)",
        "extension": ".cmd",
        "path": "test/gamma-fail.cmd",
        "risk": "mutating",
        "aliases": ["fail"],
        "examples": ["fail on purpose"],
    },
]
FAKE_NAMES = [s["name"] for s in FAKE_SCRIPTS]

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + (f"  ({detail})" if detail else ""), flush=True)


def base_env(extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = PYPATH
    env["LD_LIBRARY_PATH"] = QTFIX
    if extra:
        env.update(extra)
    return env


def run_probe(mode, names, timeout=90):
    """Write the probe to /tmp, run it as a subprocess, return it."""
    probe_dir = Path(tempfile.mkdtemp(prefix="kip-qt-probe-"))
    probe_path = probe_dir / "probe.py"
    probe_path.write_text(PROBE_CODE, encoding="ascii")
    env = base_env({"QT_QPA_PLATFORM": "offscreen"})
    args = [sys.executable, str(probe_path), mode, str(WIDGET),
            "|".join(names)]
    try:
        proc = subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout, env=env, cwd=str(probe_dir))
        return proc, probe_dir
    except subprocess.TimeoutExpired as exc:
        fake = subprocess.CompletedProcess(args, -1, stdout="",
                                           stderr="probe timed out")
        if exc.stdout:
            fake.stdout = exc.stdout.decode("utf-8", "replace") \
                if isinstance(exc.stdout, bytes) else exc.stdout
        if exc.stderr:
            fake.stderr = exc.stderr.decode("utf-8", "replace") \
                if isinstance(exc.stderr, bytes) else exc.stderr
        return fake, probe_dir


def probe_value(stdout, key):
    for line in stdout.splitlines():
        if line.startswith(key + ":"):
            return line[len(key) + 1:].strip()
    return ""


def probe_bad_stderr(stderr):
    """True if stderr shows a traceback or a hotkey error."""
    low = stderr.lower()
    return "traceback" in low or "hotkey" in low


# ---------------------------------------------------------------- fake server

HITS = []
HITS_LOCK = threading.Lock()


class FakeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the test output clean
        pass

    def _hit(self, method):
        with HITS_LOCK:
            HITS.append(method + " " + self.path.split("?")[0])

    def _send_json(self, status, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._hit("GET")
        path = self.path.split("?")[0]
        if path == "/":
            raw = b"KeepTheScriptFlow test server"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif path == "/api/scripts":
            self._send_json(200, {"scripts": FAKE_SCRIPTS})
        elif path == "/api/recents":
            self._send_json(200, {"recents": {}})
        elif path == "/api/activity":
            self._send_json(200, {"status": "idle", "running": [],
                                  "waiting": [], "done": [], "error": []})
        elif path == "/api/script":
            self._send_json(200, {"content": "# test script\n",
                                  "name": "test script"})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        self._hit("POST")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {}
        path = self.path.split("?")[0]
        if path == "/api/ask":
            self._send_json(200, {
                "ok": True, "matched": False, "method": "clarification",
                "confidence": 0.0, "candidates": [],
                "reply": "No match. Type a script number (1-3) from the "
                         "list below, or reword it."})
        elif path == "/api/run":
            self._send_json(200, {
                "ok": True, "name": body.get("name", ""),
                "exit_code": 0, "timed_out": False, "elapsed_s": 0.1,
                "stdout": "hello\n", "stderr": ""})
        elif path == "/api/pin":
            self._send_json(200, {"pinned": body.get("pinned", False)})
        elif path == "/api/confirm":
            self._send_json(200, {"cancelled": True})
        else:
            self._send_json(404, {"error": "not found"})


def wait_for_fake(timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(FAKE_BASE + "/", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


# ---------------------------------------------------------------- probe source
# Generated into /tmp by run_probe(); imports widget_qt.py BY PATH only.
# Never reads its source. ASCII only.

PROBE_CODE = r'''
import importlib.util
import os
import resource
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

MODE = sys.argv[1]
WIDGET_PATH = sys.argv[2]
NAMES = sys.argv[3].split("|") if len(sys.argv) > 3 and sys.argv[3] else []

import PySide6.QtWidgets as qw
from PySide6.QtWidgets import (QApplication, QDialog, QLabel, QListView,
                               QListWidget, QMainWindow, QScrollArea,
                               QWidget)

tray_created = []
_orig_tray = qw.QSystemTrayIcon


class RecordingTray(_orig_tray):
    def __init__(self, *args, **kwargs):
        tray_created.append(1)
        super().__init__(*args, **kwargs)


qw.QSystemTrayIcon = RecordingTray


def log(msg):
    print(msg, flush=True)


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def score_window(name, cls):
    score = 0
    if issubclass(cls, QMainWindow):
        score += 100
    if issubclass(cls, QDialog):
        score -= 200
    if "Main" in name:
        score += 50
    if "Kip" in name:
        score += 40
    if "Window" in name:
        score += 30
    return score


def find_window_class(mod):
    # Score every QWidget subclass defined in the module. Name alone is
    # not enough: KipFace contains "Kip" but is only the 60x48 face.
    # The main window wins on being a QMainWindow / non-dialog plus its
    # 340x500 size hint. Each candidate is instantiated once (failures
    # are skipped); the chosen instance is reused, not rebuilt.
    cands = []
    for name in dir(mod):
        obj = getattr(mod, name, None)
        if not isinstance(obj, type):
            continue
        if not issubclass(obj, QWidget) or obj is QWidget:
            continue
        if getattr(obj, "__module__", "") != mod.__name__:
            continue
        cands.append((name, obj))
    if not cands:
        return None, None, None, []
    scored = []
    instances = {}
    for name, cls in cands:
        score = score_window(name, cls)
        inst = None
        try:
            inst = cls()
        except Exception as exc:
            log("PROBE-CANDIDATE-SKIP: %s (%r)" % (name, exc))
        if inst is not None:
            instances[name] = inst
            try:
                hint = inst.sizeHint()
                score += (hint.width() * hint.height()) / 1000.0
            except Exception:
                pass
        scored.append((score, name, cls))
    scored.sort(key=lambda item: item[0], reverse=True)
    log("PROBE-CANDIDATES: %s"
        % ([(n, round(s, 1)) for s, n, _ in scored],))
    for score, name, cls in scored:
        if name in instances:
            return name, cls, instances[name], [n for _, n, _ in scored]
    return None, None, None, [n for _, n, _ in scored]


def list_texts(window):
    texts = []
    kind = "none"
    for lw in window.findChildren(QListWidget):
        kind = "QListWidget"
        for i in range(lw.count()):
            item = lw.item(i)
            if item is not None:
                texts.append(item.text())
    if not texts:
        for lv in window.findChildren(QListView):
            model = lv.model()
            if model is None:
                continue
            kind = "QListView"
            for row in range(model.rowCount()):
                texts.append(str(model.data(model.index(row, 0)) or ""))
    if not texts:
        for sa in window.findChildren(QScrollArea):
            inner = sa.widget()
            if inner is None:
                continue
            labels = inner.findChildren(QLabel)
            if labels:
                kind = "QScrollArea"
                texts.extend(lbl.text() for lbl in labels)
    return kind, texts


def shutdown(app, win):
    # Mimic a real quit: close the window, let the event loop drain so
    # worker threads (e.g. the /api/activity poller) can stop, then
    # quit the app. An abrupt sys.exit leaves the poll thread emitting
    # on deleted Qt objects, which is a teardown artifact, not a
    # widget behaviour under test.
    try:
        win.close()
    except Exception:
        pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.05)
    try:
        app.quit()
    except Exception:
        pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.05)


def main():
    spec = importlib.util.spec_from_file_location("widget_qt", WIDGET_PATH)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        log("PROBE-IMPORT: ok")
    except Exception as exc:
        log("PROBE-IMPORT: FAIL %r" % (exc,))
        return 2
    try:
        import ctypes
        import ctypes.wintypes
        ok_msg = hasattr(ctypes.wintypes, "MSG")
        ok_mod = hasattr(getattr(mod, "ctypes", None), "wintypes")
        log("PROBE-CTYPES-MSG: %s" % ("ok" if ok_msg and ok_mod else "FAIL"))
    except Exception as exc:
        log("PROBE-CTYPES-MSG: FAIL %r" % (exc,))
        return 2

    app = QApplication(sys.argv[:1])
    (name, cls, win, all_names) = find_window_class(mod)
    if win is None:
        log("PROBE-WINDOW-CLASS: none")
        return 2
    log("PROBE-WINDOW-CLASS: %s" % name)
    log("PROBE-CONSTRUCT: ok")
    win.show()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.05)
    log("PROBE-VISIBLE: %s" % (win.isVisible(),))
    log("PROBE-TRAY-CREATED: %d" % len(tray_created))
    log("PROBE-TRAY-AVAILABLE: %s"
        % (qw.QSystemTrayIcon.isSystemTrayAvailable(),))
    if not win.isVisible():
        log("PROBE-RSS-MB: %.1f" % rss_mb())
        shutdown(app, win)
        return 1

    if MODE == "integration":
        kind = "none"
        texts = []
        found = []
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            app.processEvents()
            kind, texts = list_texts(win)
            joined = "\n".join(texts)
            found = [n for n in NAMES if n in joined]
            if NAMES and len(found) == len(NAMES):
                break
            time.sleep(0.2)
        log("PROBE-LIST-KIND: %s" % kind)
        log("PROBE-NAMES-FOUND: %s" % (found,))
        log("PROBE-LIST-TEXTS: %r" % ("\n".join(texts)[:2000],))
        log("PROBE-RSS-MB: %.1f" % rss_mb())
        ok = bool(NAMES) and len(found) == len(NAMES) and kind != "none"
        shutdown(app, win)
        return 0 if ok else 1

    log("PROBE-RSS-MB: %.1f" % rss_mb())
    shutdown(app, win)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def main():
    # 0. This test file itself is ASCII-only.
    try:
        Path(__file__).read_bytes().decode("ascii")
        check("qt-test.py is ASCII-only", True)
    except UnicodeDecodeError as exc:
        check("qt-test.py is ASCII-only", False, str(exc))

    # 0b. qt-test.py compiles.
    comp = subprocess.run([sys.executable, "-m", "py_compile",
                           str(Path(__file__).resolve())],
                          capture_output=True, text=True, timeout=30)
    check("qt-test.py py_compile", comp.returncode == 0,
          comp.stderr[-200:] if comp.returncode else "")

    # 1. widget_qt.py --self-test, run from the project folder.
    selftest = subprocess.run(
        SELF_TEST_CMD, capture_output=True, text=True, timeout=120,
        env=base_env(), cwd=str(HERE))
    out = selftest.stdout + selftest.stderr
    summary = re.search(r"SELF-TEST: (\d+) passed, (\d+) failed", out)
    pass_lines = len(re.findall(r"^PASS:", out, re.MULTILINE))
    ok_summary = bool(summary) and summary.group(1) == str(
        EXPECTED_SELF_TEST_PASSES) and summary.group(2) == "0"
    check("self-test exit 0 + summary 48 passed, 0 failed",
          selftest.returncode == 0 and ok_summary,
          f"exit={selftest.returncode} "
          f"summary={summary.group(0) if summary else 'none'}")
    check("self-test prints 48 PASS: lines",
          pass_lines == EXPECTED_SELF_TEST_PASSES,
          f"PASS: lines={pass_lines}")

    # 2. Offscreen window-construct probe (no server running).
    proc, _probe_dir = run_probe("construct", [])
    out = proc.stdout or ""
    err = proc.stderr or ""
    rss = probe_value(out, "PROBE-RSS-MB")
    check("construct probe exit 0",
          proc.returncode == 0,
          f"exit={proc.returncode} stderr={err[-300:]!r}" if proc.returncode
          else f"window={probe_value(out, 'PROBE-WINDOW-CLASS')}")
    check("construct probe: main window visible offscreen",
          probe_value(out, "PROBE-VISIBLE") == "True",
          f"visible={probe_value(out, 'PROBE-VISIBLE')!r} "
          f"class={probe_value(out, 'PROBE-WINDOW-CLASS')}")
    check("construct probe: no QSystemTrayIcon created offscreen",
          probe_value(out, "PROBE-TRAY-CREATED") == "0",
          f"created={probe_value(out, 'PROBE-TRAY-CREATED')!r} "
          f"available={probe_value(out, 'PROBE-TRAY-AVAILABLE')!r}")
    check("construct probe: ctypes.wintypes.MSG resolves at import",
          probe_value(out, "PROBE-CTYPES-MSG") == "ok",
          probe_value(out, "PROBE-CTYPES-MSG"))
    check("construct probe: no traceback / hotkey error on stderr",
          not probe_bad_stderr(err),
          f"stderr={err[-300:]!r}" if probe_bad_stderr(err) else "")
    try:
        rss_num = float(rss)
    except ValueError:
        rss_num = 0.0
    check("construct probe: offscreen RSS measured",
          rss_num > 0,
          f"RSS={rss_num:.1f} MB" if rss_num > 0 else "no RSS line")

    # 3. Fake-server integration probe.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", FAKE_PORT),
                                             FakeHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if not wait_for_fake():
            check("fake server starts on 127.0.0.1:8422", False, "no reply")
            server.shutdown()
            server.server_close()
            return finish()
        check("fake server starts on 127.0.0.1:8422", True)
        with HITS_LOCK:
            HITS.clear()
        proc, _probe_dir = run_probe("integration", FAKE_NAMES)
        out = proc.stdout or ""
        err = proc.stderr or ""
        rss2 = probe_value(out, "PROBE-RSS-MB")
        try:
            rss2_num = float(rss2)
        except ValueError:
            rss2_num = 0.0
        check("integration probe exit 0",
              proc.returncode == 0,
              f"exit={proc.returncode} stderr={err[-300:]!r}"
              if proc.returncode else "")
        check("integration probe: list widget located by introspection",
              probe_value(out, "PROBE-LIST-KIND") != "none",
              f"kind={probe_value(out, 'PROBE-LIST-KIND')!r}")
        found_raw = probe_value(out, "PROBE-NAMES-FOUND")
        try:
            found = eval(found_raw) if found_raw else []
        except Exception:
            found = []
        check("integration probe: all 3 canned script names in the list",
              found == FAKE_NAMES,
              f"found={found} "
              f"texts={probe_value(out, 'PROBE-LIST-TEXTS')[:300]!r}")
        check("integration probe: no QSystemTrayIcon created offscreen",
              probe_value(out, "PROBE-TRAY-CREATED") == "0",
              f"created={probe_value(out, 'PROBE-TRAY-CREATED')!r}")
        check("integration probe: no traceback / hotkey error on stderr",
              not probe_bad_stderr(err),
              f"stderr={err[-300:]!r}" if probe_bad_stderr(err) else "")
        check("integration probe: offscreen RSS measured",
              rss2_num > 0,
              f"RSS={rss2_num:.1f} MB" if rss2_num > 0 else "no RSS line")
        with HITS_LOCK:
            hits = sorted(set(HITS))
        check("fake server saw GET /api/scripts from the widget",
              "GET /api/scripts" in hits, f"hits={hits}")
        if rss2_num > 0:
            print(f"INFO  offscreen RSS (integration probe): "
                  f"{rss2_num:.1f} MB", flush=True)
    finally:
        server.shutdown()
        server.server_close()

    return finish()


def finish():
    failed = [r for r in RESULTS if not r[1]]
    print(f"\nQT-TEST: {len(RESULTS) - len(failed)} passed, "
          f"{len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
