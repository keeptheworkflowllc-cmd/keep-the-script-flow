#!/usr/bin/env python3
"""One-off VM screenshot helper for the restyled widget (not part of
vm-test.py): start the test server, open the widget under a virtual
display, and save PNGs of the idle / thinking / happy states and the
plan dialog to test/.

Run:  xvfb-run -a /tmp/shot-venv/bin/python test/widget-screenshot.py
Requires mss (pip install mss) for the capture.
"""
import importlib.util
import os
import subprocess
import sys
import time
import tkinter as tk
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "http://127.0.0.1:8422"
TOKEN = "test-token-widget-check"
OUT = os.path.join(HERE, "test")


def shot(shotter, app, name):
    import mss.tools
    app.root.update_idletasks()
    app.root.update()
    x, y = app.root.winfo_x(), app.root.winfo_y()
    w, h = app.root.winfo_width(), app.root.winfo_height()
    path = os.path.join(OUT, name)
    img = shotter.grab({"top": y, "left": x, "width": w, "height": h,
                        "mon": 1})
    mss.tools.to_png(img.rgb, img.size, output=path)
    print("saved", path)


def main():
    import mss
    env = dict(os.environ)
    env["KEEPTHESCRIPTFLOW_TOKEN"] = TOKEN
    server = subprocess.Popen(
        [sys.executable, "server.py", "--config",
         "test/config-test.json", "--host", "127.0.0.1",
         "--port", "8422"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, cwd=HERE)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(BASE + "/", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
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

        with mss.mss() as shotter:
            # 1. Idle — list loaded, Muse smiling.
            app._set_expression("idle")
            time.sleep(0.3)
            shot(shotter, app, "widget-idle.png")

            # 2. Thinking — eyes up, "o" mouth, dots.
            app._set_expression("thinking")
            time.sleep(0.3)
            shot(shotter, app, "widget-thinking.png")

            # 3. Happy — run hello.ps1 (read-only) and catch the
            # happy expression + the green check row.
            app.api.token = TOKEN
            hello = [s for s in app.scripts
                     if s["id"].endswith("hello.ps1")][0]
            before = app.last_results.get(hello["id"])
            app._on_run(hello)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                root.update()
                time.sleep(0.05)
                cur = app.last_results.get(hello["id"])
                if cur is not None and cur is not before:
                    break
            app._set_expression("happy")  # hold it for the shot
            time.sleep(0.2)
            shot(shotter, app, "widget-happy.png")

            # 4. Plan dialog for the mutating script.
            app._set_expression("idle")
            fail = [s for s in app.scripts
                    if s["id"].endswith("fail.cmd")][0]
            app._on_run(fail)
            time.sleep(0.5)
            root.update()
            if app._plan_ctx is not None:
                import mss.tools
                dlg = app._plan_ctx["dialog"]
                x, y = dlg.winfo_x(), dlg.winfo_y()
                w, h = dlg.winfo_width(), dlg.winfo_height()
                path = os.path.join(OUT, "widget-plan.png")
                img = shotter.grab({"top": y, "left": x, "width": w,
                                    "height": h, "mon": 1})
                mss.tools.to_png(img.rgb, img.size, output=path)
                print("saved", path)
        app._quit()
        print("done")
        return 0
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    sys.exit(main())
