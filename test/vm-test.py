#!/usr/bin/env python3
"""VM test for KeepTheScriptFlow. Starts server.py against the fake
scripts folder (with shim runners standing in for powershell.exe/cmd),
checks every endpoint, then stops the server.

Run from the build folder:  python3 test/vm-test.py
Exit 0 = all checks pass.

The test token below is a clearly fake test-only value, never a real
secret. The server executes the fake scripts by path (via its own
/api/run endpoint, as the page would) — this harness only reads the
API's JSON output, never the fixture files.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SERVER = HERE / "server.py"
TEST_CONFIG = HERE / "test" / "config-test.json"
BASE = "http://127.0.0.1:8422"
TEST_TOKEN = "test-token-vm-only-not-a-real-secret"

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def req(method, path, body=None, token=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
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
    except Exception as exc:  # connection refused etc.
        return None, str(exc)


def wait_for_server(proc, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        status, _ = req("GET", "/")
        if status == 200:
            return True
        time.sleep(0.5)
    return False


def main():
    for shim in ("test/bin/powershell", "test/bin/cmd"):
        os.chmod(HERE / shim, 0o755)

    # 1. Fail closed: no token -> exit 78, server never starts.
    env = {k: v for k, v in os.environ.items()
           if k != "KEEPTHESCRIPTFLOW_TOKEN"}
    proc = subprocess.run(
        [sys.executable, str(SERVER), "--config", str(TEST_CONFIG)],
        capture_output=True, text=True, timeout=30, env=env, cwd=str(HERE))
    check("fail-closed: no token -> exit 78",
          proc.returncode == 78, f"exit={proc.returncode}")

    # 1b. Generate the allowlist + embeddings (stub provider, no
    # real Ollama needed). The test regenerates these every run.
    gen = subprocess.run(
        [sys.executable, str(SERVER), "--config", str(TEST_CONFIG),
         "--generate-allowlist", "--generate-embeddings"],
        capture_output=True, text=True, timeout=30, env=env, cwd=str(HERE))
    check("generate allowlist + embeddings -> exit 0",
          gen.returncode == 0, gen.stderr[-200:] if gen.returncode else "")
    allow = json.loads((HERE / "test" / "scripts.json").read_text())
    by_allow = {e["id"]: e for e in allow}
    check("scripts.json: hello.ps1 read-only, others mutating",
          len(by_allow) == 4
          and by_allow.get("fake-scripts/hello.ps1", {}).get("risk")
          == "read-only"
          and by_allow.get("fake-scripts/fail.cmd", {}).get("risk")
          == "mutating"
          and by_allow.get("fake-scripts/sub/nested.ps1", {}).get("risk")
          == "mutating",
          str({k: v.get("risk") for k, v in by_allow.items()}))
    check("scripts.json entries carry aliases + examples",
          all(len(e.get("aliases", [])) >= 3
              and len(e.get("examples", [])) >= 5
              for e in allow),
          "")
    emb = json.loads((HERE / "test" / "scripts-embeddings.json")
                     .read_text())
    check("scripts-embeddings.json has 4 stub vectors",
          len(emb.get("vectors", {})) == 4, str(emb.get("provider")))

    # Clear the run log so the log checks below see only this run.
    log_path = HERE / "test" / "logs" / "runs.jsonl"
    if log_path.exists():
        log_path.unlink()

    # Clear recents so the run counts below are deterministic.
    recents_path = HERE / "test" / "recents.json"
    if recents_path.exists():
        recents_path.unlink()

    # 2. Start the server with the test token.
    env = dict(os.environ)
    env["KEEPTHESCRIPTFLOW_TOKEN"] = TEST_TOKEN
    server = subprocess.Popen(
        [sys.executable, str(SERVER), "--config", str(TEST_CONFIG),
         "--host", "127.0.0.1", "--port", "8422"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, env=env, cwd=str(HERE))
    try:
        if not wait_for_server(server):
            out = ""
            try:
                out = server.stdout.read() if server.stdout else ""
            except Exception:
                pass
            check("server starts with test token", False, out[-500:])
            return 1

        # 3. GET / -> 200, serves the page.
        status, body = req("GET", "/")
        check("GET / -> 200 + page",
              status == 200 and "KeepTheScriptFlow" in str(body),
              f"status={status}")

        # 4. GET /api/scripts -> lists all four fake scripts.
        status, data = req("GET", "/api/scripts")
        scripts = data.get("scripts", []) if isinstance(data, dict) else []
        ids = {s.get("id") for s in scripts}
        expected = {"fake-scripts/hello.ps1", "fake-scripts/fail.cmd",
                    "fake-scripts/no-desc.bat",
                    "fake-scripts/sub/nested.ps1"}
        check("GET /api/scripts lists all 4 fake scripts",
              status == 200 and ids == expected,
              f"status={status} ids={sorted(ids)}")
        by_id = {s.get("id"): s for s in scripts}
        check("description from .ps1 header comment",
              by_id.get("fake-scripts/hello.ps1", {}).get("description", "")
              .startswith("Hello test script"),
              by_id.get("fake-scripts/hello.ps1", {}).get("description", ""))
        check("description from REM comment",
              by_id.get("fake-scripts/fail.cmd", {}).get("description", "")
              .startswith("Test script that fails"),
              by_id.get("fake-scripts/fail.cmd", {}).get("description", ""))
        check("no header comment -> empty description",
              by_id.get("fake-scripts/no-desc.bat", {}).get("description")
              == "", repr(by_id.get("fake-scripts/no-desc.bat", {})
                          .get("description")))

        # 5. GET /api/script -> content; traversal + unknown -> 404.
        status, data = req("GET", "/api/script?name=fake-scripts/hello.ps1")
        check("GET /api/script returns content",
              status == 200 and "hello from hello.ps1" in
              str(data.get("content", "")), f"status={status}")
        status, _ = req("GET", "/api/script?name=../server.py")
        check("GET /api/script traversal id -> 404", status == 404,
              f"status={status}")
        status, _ = req("GET", "/api/script?name=fake-scripts/nope.ps1")
        check("GET /api/script unknown id -> 404", status == 404,
              f"status={status}")

        # 6. POST /api/run auth: no token 401, wrong token 401.
        status, _ = req("POST", "/api/run",
                        {"name": "fake-scripts/hello.ps1"})
        check("POST /api/run no token -> 401", status == 401,
              f"status={status}")
        status, _ = req("POST", "/api/run",
                        {"name": "fake-scripts/hello.ps1"}, token="WRONG")
        check("POST /api/run wrong token -> 401", status == 401,
              f"status={status}")

        # 7. POST /api/run with token: hello.ps1 succeeds.
        status, data = req("POST", "/api/run",
                           {"name": "fake-scripts/hello.ps1"},
                           token=TEST_TOKEN)
        check("POST /api/run hello.ps1 -> 200, exit 0, output returned",
              status == 200 and data.get("ok") is True
              and data.get("exit_code") == 0
              and "hello from hello.ps1" in data.get("stdout", ""),
              f"status={status} exit={data.get('exit_code')} "
              f"stdout={data.get('stdout', '')!r}")

        # 8. Failing script: exit code + stderr captured, ok false.
        status, data = req("POST", "/api/run",
                           {"name": "fake-scripts/fail.cmd"},
                           token=TEST_TOKEN)
        check("POST /api/run fail.cmd -> exit 3, stderr captured",
              status == 200 and data.get("ok") is False
              and data.get("exit_code") == 3
              and "fail script stdout" in data.get("stdout", "")
              and "fail script stderr" in data.get("stderr", ""),
              f"status={status} exit={data.get('exit_code')} "
              f"stderr={data.get('stderr', '')!r}")

        # 9. Nested script + no-desc script run fine.
        status, data = req("POST", "/api/run",
                           {"name": "fake-scripts/sub/nested.ps1"},
                           token=TEST_TOKEN)
        check("POST /api/run nested.ps1 -> 200, exit 0",
              status == 200 and data.get("exit_code") == 0
              and "hello from nested.ps1" in data.get("stdout", ""),
              f"status={status}")
        status, data = req("POST", "/api/run",
                           {"name": "fake-scripts/no-desc.bat"},
                           token=TEST_TOKEN)
        check("POST /api/run no-desc.bat -> 200, exit 0",
              status == 200 and data.get("exit_code") == 0,
              f"status={status}")

        # 10. Unknown id + bad body -> 404 / 400.
        status, _ = req("POST", "/api/run",
                        {"name": "fake-scripts/nope.ps1"}, token=TEST_TOKEN)
        check("POST /api/run unknown id -> 404", status == 404,
              f"status={status}")
        status, _ = req("POST", "/api/run", {"wrong": "field"},
                        token=TEST_TOKEN)
        check("POST /api/run bad body -> 400", status == 400,
              f"status={status}")

        # 11. GET /api/scripts now carries risk, aliases, examples.
        status, data = req("GET", "/api/scripts")
        scripts = data.get("scripts", []) if isinstance(data, dict) else []
        by_id = {s.get("id"): s for s in scripts}
        check("GET /api/scripts returns risk/aliases/examples",
              status == 200
              and by_id.get("fake-scripts/hello.ps1", {}).get("risk")
              == "read-only"
              and by_id.get("fake-scripts/fail.cmd", {}).get("risk")
              == "mutating"
              and len(by_id.get("fake-scripts/hello.ps1", {})
                      .get("aliases", [])) >= 3
              and len(by_id.get("fake-scripts/hello.ps1", {})
                      .get("examples", [])) >= 5,
              f"status={status}")
        check("GET /api/scripts reports router info",
              isinstance(data, dict)
              and data.get("router", {}).get("embeddings") == 4
              and data.get("router", {}).get("brain_provider") == "ollama",
              str(data.get("router") if isinstance(data, dict) else data))

        # 12. /api/ask keyword match, read-only -> runs immediately.
        status, data = req("POST", "/api/ask", {"text": "run hello.ps1"},
                           token=TEST_TOKEN)
        check("POST /api/ask keyword read-only -> runs, method keyword",
              status == 200 and data.get("matched") is True
              and data.get("method") == "keyword"
              and data.get("script_id") == "fake-scripts/hello.ps1"
              and data.get("needs_confirmation") is False
              and data.get("run", {}).get("exit_code") == 0,
              f"status={status} method={data.get('method')}")

        # 12b. /api/ask fuzzy match (typo) -> hello.ps1, auto-run.
        status, data = req("POST", "/api/ask", {"text": "run helo"},
                           token=TEST_TOKEN)
        check("POST /api/ask fuzzy typo -> hello.ps1, method fuzzy",
              status == 200 and data.get("matched") is True
              and data.get("method") == "fuzzy"
              and data.get("script_id") == "fake-scripts/hello.ps1"
              and data.get("needs_confirmation") is False
              and data.get("run", {}).get("exit_code") == 0,
              f"status={status} method={data.get('method')} "
              f"conf={data.get('confidence')}")

        # 12c. /api/ask acronym match ("hp" = hello ps1).
        status, data = req("POST", "/api/ask", {"text": "hp"},
                           token=TEST_TOKEN)
        check("POST /api/ask acronym -> hello.ps1, method fuzzy",
              status == 200 and data.get("matched") is True
              and data.get("method") == "fuzzy"
              and data.get("script_id") == "fake-scripts/hello.ps1",
              f"status={status} method={data.get('method')}")

        # 13. /api/ask embedding match (no keyword or fuzzy phrase in
        # the text — only shared vocabulary). The reply carries the
        # typed plan: args always empty, mutating from the risk.
        status, data = req("POST", "/api/ask",
                           {"text": "please do the thing that exits"},
                           token=TEST_TOKEN)
        check("POST /api/ask embedding match -> fail.cmd, pending",
              status == 200 and data.get("matched") is True
              and data.get("method") == "embedding"
              and data.get("script_id") == "fake-scripts/fail.cmd"
              and data.get("needs_confirmation") is True
              and data.get("run_id"),
              f"status={status} method={data.get('method')} "
              f"conf={data.get('confidence')}")
        plan = data.get("plan", {})
        check("POST /api/ask pending carries a typed plan",
              plan.get("script_id") == "fake-scripts/fail.cmd"
              and plan.get("mutating") is True
              and plan.get("args") == []
              and plan.get("why"),
              str(plan))
        run_id = data.get("run_id", "")

        # 14. confirm yes -> runs the mutating script.
        status, data = req("POST", "/api/confirm",
                           {"run_id": run_id, "yes": True},
                           token=TEST_TOKEN)
        check("POST /api/confirm yes -> runs fail.cmd, exit 3",
              status == 200 and data.get("run", {}).get("exit_code") == 3,
              f"status={status}")

        # 15. confirm no -> cancelled, script does not run.
        status, data = req("POST", "/api/ask", {"text": "run fail.cmd"},
                           token=TEST_TOKEN)
        run_id_no = data.get("run_id", "")
        status, data = req("POST", "/api/confirm",
                           {"run_id": run_id_no, "yes": False},
                           token=TEST_TOKEN)
        check("POST /api/confirm no -> cancelled",
              status == 200 and data.get("cancelled") is True,
              f"status={status}")

        # 16. confirm after the 2 s test timeout -> 410 expired.
        status, data = req("POST", "/api/ask", {"text": "run fail.cmd"},
                           token=TEST_TOKEN)
        run_id_exp = data.get("run_id", "")
        time.sleep(3)
        status, data = req("POST", "/api/confirm",
                           {"run_id": run_id_exp, "yes": True},
                           token=TEST_TOKEN)
        check("POST /api/confirm expired -> 410",
              status == 410 and data.get("error") == "confirmation expired",
              f"status={status}")

        # 17. /api/ask no match -> clarification, no script.
        status, data = req("POST", "/api/ask",
                           {"text": "make me a sandwich with extra pickles"},
                           token=TEST_TOKEN)
        check("POST /api/ask no match -> clarification",
              status == 200 and data.get("matched") is False
              and data.get("method") == "clarification",
              f"status={status} method={data.get('method')}")

        # 18. /api/ask auth: no token 401, wrong token 401.
        status, _ = req("POST", "/api/ask", {"text": "run hello.ps1"})
        check("POST /api/ask no token -> 401", status == 401,
              f"status={status}")
        status, _ = req("POST", "/api/ask", {"text": "run hello.ps1"},
                        token="WRONG")
        check("POST /api/ask wrong token -> 401", status == 401,
              f"status={status}")

        # 18b. Recents: completed runs are counted per script.
        status, data = req("GET", "/api/recents")
        recents = data.get("recents", {}) if isinstance(data, dict) else {}
        check("GET /api/recents counts completed runs",
              status == 200
              and recents.get("fake-scripts/hello.ps1", {}).get("runs", 0)
              >= 3
              and recents.get("fake-scripts/fail.cmd", {}).get("runs", 0)
              >= 2,
              str({k: v.get("runs") for k, v in recents.items()}))

        # 18c. Pin: star/unstar needs the token and a known id.
        status, _ = req("POST", "/api/pin",
                        {"script_id": "fake-scripts/fail.cmd",
                         "pinned": True})
        check("POST /api/pin no token -> 401", status == 401,
              f"status={status}")
        status, _ = req("POST", "/api/pin",
                        {"script_id": "fake-scripts/nope.ps1",
                         "pinned": True}, token=TEST_TOKEN)
        check("POST /api/pin unknown id -> 404", status == 404,
              f"status={status}")
        status, data = req("POST", "/api/pin",
                           {"script_id": "fake-scripts/fail.cmd",
                            "pinned": True}, token=TEST_TOKEN)
        check("POST /api/pin pins fail.cmd",
              status == 200 and data.get("pinned") is True,
              f"status={status}")
        status, data = req("GET", "/api/recents")
        recents = data.get("recents", {}) if isinstance(data, dict) else {}
        check("GET /api/recents shows the pin",
              recents.get("fake-scripts/fail.cmd", {}).get("pinned")
              is True, "")
        status, data = req("POST", "/api/pin",
                           {"script_id": "fake-scripts/fail.cmd",
                            "pinned": False}, token=TEST_TOKEN)
        check("POST /api/pin unpins again", status == 200
              and data.get("pinned") is False, f"status={status}")

        # 19. runs.jsonl records the runs (auto/yes/no/expired), and
        # never the token.
        lines = []
        if log_path.exists():
            lines = [json.loads(entry) for entry in
                     log_path.read_text().splitlines() if entry.strip()]
        confs = {entry.get("confirmation") for entry in lines}
        check("logs/runs.jsonl records auto/yes/no/expired, no token",
              {"auto", "yes", "no", "expired"} <= confs
              and all(TEST_TOKEN not in json.dumps(entry) for entry in lines),
              f"entries={len(lines)} confirmations={sorted(confs)}")

        # 20. widget compiles (the Tk window itself cannot be
        # GUI-tested on this VM — no display).
        comp = subprocess.run(
            [sys.executable, "-m", "py_compile", str(HERE / "widget.pyw")],
            capture_output=True, text=True, timeout=30)
        check("widget.pyw compiles", comp.returncode == 0,
              comp.stderr[-200:] if comp.returncode else "")
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
