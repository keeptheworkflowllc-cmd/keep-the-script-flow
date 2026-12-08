#!/usr/bin/env python3
"""One-off VM verification for the widget's list path (not part of
vm-test.py): start the test server, open the widget under a virtual
display, and check the list loads from the server, rows are numbered,
the cache is written, and the position is saved on quit.

Run:  xvfb-run -a python3 test/widget-list-check.py
Requires the test server to be started separately first, or run it
with the KTSF_TEST_SERVER=1 env var to start it here.
"""
import importlib.util
import json
import os
import subprocess
import sys
import time
import tkinter as tk
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "http://127.0.0.1:8422"
TOKEN = "test-token-widget-check"


def main():
    server = None
    if os.environ.get("KTSF_TEST_SERVER"):
        env = dict(os.environ)
        env["KEEPTHESCRIPTFLOW_TOKEN"] = TOKEN
        server = subprocess.Popen(
            [sys.executable, "server.py", "--config",
             "test/config-test.json", "--host", "127.0.0.1",
             "--port", "8422"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, cwd=HERE)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(BASE + "/", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
    try:
        for f in ("widget-position.json", "widget-scripts-cache.json"):
            p = os.path.join(HERE, f)
            if os.path.exists(p):
                os.unlink(p)
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader(
            "ktsf_widget", os.path.join(HERE, "widget.pyw"))
        spec = importlib.util.spec_from_loader("ktsf_widget", loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        root = tk.Tk()
        app = mod.WidgetApp(root)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and len(app.scripts) < 4:
            root.update()
            time.sleep(0.1)
        rows = app.rows_frame.winfo_children()
        numbers = [s.get("_number") for s in app.scripts]
        cache = {}
        cache_path = os.path.join(HERE, "widget-scripts-cache.json")
        if os.path.exists(cache_path):
            cache = json.load(open(cache_path, encoding="utf-8"))
        print(f"scripts loaded: {len(app.scripts)} (want 4)")
        print(f"rows rendered: {len(rows)} (want 4)")
        print(f"row numbers: {numbers} (want [1, 2, 3, 4])")
        print(f"server_up: {app._server_up}  stale: {app.list_stale}")
        print(f"cache scripts: {len(cache.get('scripts', []))} (want 4)")
        print(f"ask hint: {app.ask_entry.get()!r}")

        # Number / "all" paths: give the widget the test token and
        # auto-confirm the "all" popup (monkeypatched messagebox).
        # Plan dialogs are driven explicitly below.
        app.api.token = TOKEN
        app.messagebox.askyesno = lambda *a, **k: True

        def _ask(text):
            app.ask_entry.delete(0, "end")
            app.ask_entry.insert(0, text)
            app._on_ask()

        def _set_entry(text):
            app.ask_entry.delete(0, "end")
            app.ask_entry.insert(0, text)

        def _wait_result(sid, timeout=10):
            # Wait for a FRESH result (a new dict object), not one left
            # over from an earlier run of the same script.
            before = app.last_results.get(sid)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                root.update()
                time.sleep(0.05)
                cur = app.last_results.get(sid)
                if cur is not None and cur is not before:
                    return True
            return False

        def _pump(seconds=1.0):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                root.update()
                time.sleep(0.05)

        def _accept_plan():
            ctx = app._plan_ctx
            assert ctx is not None, "no plan dialog open"
            app._plan_accept(ctx["on_yes"])

        # The ids come from the list itself, not an assumed order.
        sid1 = app.scripts[0]["id"]   # fail.cmd (mutating)
        sid2 = app.scripts[1]["id"]   # hello.ps1 (read-only)

        # "1" runs script 1 (mutating -> typed-plan dialog, accept it).
        _ask("1")
        _pump(0.5)
        plan_open = app._plan_ctx is not None \
            and app._plan_ctx["plan"]["script_id"] == sid1
        print(f"ask '1' -> plan dialog for script 1: {plan_open}")
        if plan_open:
            _accept_plan()
        ok1 = _wait_result(sid1) \
            and app.last_results[sid1]["ok"] is False \
            and app.last_results[sid1]["exit_code"] == 3
        print(f"ask '1' -> script 1 ({sid1}) failed (exit 3): {ok1} "
              f"({app.last_results.get(sid1)})")
        # "9" is out of range -> no run, answer says so.
        _ask("9")
        root.update()
        ok9 = "No script 9" in app.answer_label.cget("text")
        print(f"ask '9' -> out-of-range message: {ok9}")
        # "2" runs script 2 (read-only -> runs at once).
        _ask("2")
        ok2 = _wait_result(sid2) \
            and app.last_results[sid2]["ok"] is True \
            and app.last_results[sid2]["exit_code"] == 0
        print(f"ask '2' -> script 2 ({sid2}) ok: {ok2} "
              f"({app.last_results.get(sid2)})")

        # Live filter: typing "helo" filters to hello.ps1 on top, and
        # Enter runs it (fuzzy top match). The row shows check + exit
        # code + output snippet.
        _set_entry("helo")
        app._apply_filter()
        root.update()
        filt = [s["id"] for s in app.displayed_scripts]
        ok_filt = filt == [sid2] and app._filter_top_raw >= 0.6
        print(f"filter 'helo' -> displayed {filt}, top raw "
              f"{app._filter_top_raw:.2f}: {ok_filt}")
        app._on_ask()
        ok_filt_run = _wait_result(sid2)
        label = ""
        widgets = app._row_widgets.get(sid2) or {}
        if widgets.get("state") is not None:
            label = widgets["state"].cget("text")
        ok_snip = "✓ 0 · hello from hello.ps1" in label
        print(f"filter Enter -> ran top match, row shows {label!r}: "
              f"{ok_filt_run and ok_snip}")

        # Keyboard: clear the filter, Down moves the selection,
        # Enter (via _run_selected) runs the selected row.
        _set_entry("")
        app._apply_filter()
        root.update()
        app._on_arrow(1)
        ok_arrow = app.selected_idx == 1
        app._run_selected()
        ok_key = _wait_result(sid2) \
            and app.displayed_scripts[app.selected_idx]["id"] == sid2
        print(f"arrow Down -> selected_idx {app.selected_idx}: {ok_arrow}; "
              f"Enter runs selected ({sid2}): {ok_key}")

        # Star toggle: pin hello.ps1 -> it moves to the top; unpin
        # restores scan order.
        hello = [s for s in app.scripts if s["id"] == sid2][0]
        app._on_pin_toggle(hello)
        _pump(2.0)
        ok_pin = app.recents.get(sid2, {}).get("pinned") is True \
            and app.displayed_scripts[0]["id"] == sid2
        print(f"pin hello -> pinned, first row: {ok_pin}")
        app._on_pin_toggle(hello)
        _pump(2.0)
        ok_unpin = app.recents.get(sid2, {}).get("pinned") is False \
            and app.displayed_scripts[0]["id"] == sid1
        print(f"unpin hello -> scan order restored: {ok_unpin}")

        # Plan dialog View: open it for fail.cmd, check the viewer
        # shows the script content, close the viewer, cancel the plan.
        fail = [s for s in app.scripts if s["id"] == sid1][0]
        app._on_run(fail)
        _pump(0.5)
        ctx = app._plan_ctx
        ok_dialog = ctx is not None \
            and ctx["plan"]["args"] == [] \
            and ctx["plan"]["mutating"] is True
        print(f"plan dialog opens with typed plan: {ok_dialog} "
              f"({ctx['plan'] if ctx else None})")
        viewer = None
        if ctx is not None:
            app._plan_view(ctx["plan"])
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and viewer is None:
                root.update()
                time.sleep(0.05)
                for child in root.winfo_children():
                    if child.winfo_class() == "Toplevel" \
                            and child.title().startswith("View"):
                        viewer = child
        view_text = ""
        if viewer is not None:
            # ScrolledText is a Frame holding the Text widget.
            def _find_text(widget):
                if widget.winfo_class() == "Text":
                    return widget
                for child in widget.winfo_children():
                    found = _find_text(child)
                    if found is not None:
                        return found
                return None
            text_w = _find_text(viewer)
            if text_w is not None:
                view_text = text_w.get("1.0", "end")
        ok_view = viewer is not None and "fail script stdout" in view_text
        print(f"plan View -> viewer shows script content: {ok_view}")
        if viewer is not None:
            app._viewer_close(viewer)
            _pump(0.3)
        if app._plan_ctx is not None:
            ctx = app._plan_ctx
            app._plan_cancel(ctx["on_no"])
            _pump(0.3)
        ok_cancelled = app._plan_ctx is None
        print(f"plan Cancel -> dialog closed: {ok_cancelled}")

        # "all" stops on error: row 1 (fail.cmd) fails, the rest never
        # run. Reset the results first so "never ran" is observable.
        app.last_results = {}
        app._recompute_display()
        _ask("all")
        deadline = time.monotonic() + 15
        stopped = False
        while time.monotonic() < deadline:
            root.update()
            time.sleep(0.1)
            if "Stopped after 1 of 4" in app.status_label.cget("text"):
                stopped = True
                break
        others_idle = all(s["id"] not in app.last_results
                          for s in app.scripts[1:])
        print(f"ask 'all' -> stopped after row 1, rest idle: "
              f"{stopped and others_idle} "
              f"(results: {sorted(app.last_results)})")
        ok_all = stopped and others_idle

        # Clarification path points at the numbered list.
        app._handle_ask_result(200, {"matched": False,
                                     "method": "clarification",
                                     "reply": "I could not match that.",
                                     "candidates": []})
        ok_clar = "Type a script number" in app.answer_label.cget("text")
        print(f"clarification -> points at numbered list: {ok_clar}")

        app._quit()
        print("position saved:",
              os.path.exists(os.path.join(HERE, "widget-position.json")))
        ok = (len(app.scripts) == 4 and len(rows) == 4
              and numbers == [1, 2, 3, 4] and app._server_up
              and not app.list_stale
              and len(cache.get("scripts", [])) == 4
              and ok1 and ok9 and ok2 and ok_filt and ok_filt_run
              and ok_snip and ok_arrow and ok_key and ok_pin and ok_unpin
              and ok_dialog and ok_view and ok_cancelled and ok_all
              and ok_clar)
        print("WIDGET LIST CHECK:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        if server is not None:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    sys.exit(main())
