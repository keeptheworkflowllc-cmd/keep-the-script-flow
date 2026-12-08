#!/usr/bin/env python3
# Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
"""KeepTheScriptFlow — one page that lists every script in the user's
script folders and runs them on demand.

Small server, Python standard library only, no dependencies.
Runs on the laptop (Windows). Binds the host in config.json (0.0.0.0 so
the phone can reach it on home Wi-Fi) — POST /api/run therefore
requires a bearer token (KEEPTHESCRIPTFLOW_TOKEN env var); GET /,
GET /api/scripts and GET /api/script stay public (read-only).
See README.md.

What it does:
  * Scans the folders in config.json on every request (fresh view of
    disk — add a script and it shows up without a restart).
  * GET  /            -> the dashboard page (index.html).
  * GET  /api/scripts -> the script list as JSON (now with risk,
    aliases, and examples per script).
  * GET  /api/script?name=<id> -> one script's content, read-only.
  * POST /api/run     -> runs ONE script, by id, from the scan
    folders only. It never runs anything else.
  * POST /api/ask     -> routes a plain-words request to one script:
    exact keyword/alias match, then fuzzy (difflib + substring +
    acronym, Flow-Launcher style), then embeddings cosine similarity,
    then ONE structured-output brain call as a tie-breaker. Read-only
    scripts auto-run; mutating scripts wait for POST /api/confirm.
    The reply carries a typed plan {script_id, name, why, mutating,
    args} — args is always empty; nothing the router or the brain
    says ever becomes a command line.
  * POST /api/confirm -> answers a pending mutating run (yes/no);
    pendings expire after 60 s.
  * GET  /api/recents  -> {runs, last_run, pinned} per script.
  * GET  /api/activity -> what Kip is doing right now (state,
    doing, detail, last run) — public, read-only; the page polls it
    every ~2 s to animate the character.
  * POST /api/pin      -> star/unstar a script (token required).
  * Every run is appended to logs/runs.jsonl (never the token).

What it does NOT do:
  * It holds no secrets. The token comes from the
    KEEPTHESCRIPTFLOW_TOKEN env var — never from config.json, never
    in code, never logged, never shown in the UI, never written to
    disk by this program.
  * It never runs a script outside the configured scan folders, and
    never runs anything the browser sends — the browser sends only
    an id; the path comes from the scan.
  * It never edits a script. The page is view + run only.

Run:  python server.py        (then open http://127.0.0.1:8422)
      python server.py --port 8422 --host 127.0.0.1
      python server.py --config test/config-test.json   (VM test)
      python server.py --generate-allowlist     (write scripts.json)
      python server.py --generate-embeddings    (write scripts-embeddings.json)
"""
import argparse
import datetime
import difflib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
INDEX_PATH = HERE / "index.html"
LOG_PATH = HERE / "keep-the-script-flow.log"

# ---------------------------------------------------------------- auth guard
# Same pattern as KeepTheTunnelFlow (see its AUTH.md): bearer-token auth
# on the MUTATING endpoint only. The page binds 0.0.0.0 (so the phone
# can reach it on home Wi-Fi), which means anyone on the LAN could call
# POST /api/run without this guard. GET /, GET /api/scripts and
# GET /api/script stay public (read-only).
# Token comes from the KEEPTHESCRIPTFLOW_TOKEN env var — never from
# config.json, never in code, never logged. Generate one with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
# Fail closed: if the env var is unset, main() refuses to start the
# server (see the check in main()). Clients send:
#   Authorization: Bearer <token>
# Comparison is hmac.compare_digest (constant time). The presented token
# is never logged.
AUTH_TOKEN = os.environ.get("KEEPTHESCRIPTFLOW_TOKEN", "")

# ---------------------------------------------------------------- logging
logger = logging.getLogger("keep-the-script-flow")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler(sys.stdout))
try:
    logger.addHandler(RotatingFileHandler(LOG_PATH, maxBytes=1_000_000,
                                         backupCount=1, encoding="utf-8"))
except OSError as exc:  # read-only folder etc: stdout logging still works
    print(f"warning: could not open log file {LOG_PATH}: {exc}", file=sys.stderr)
for handler in logger.handlers:
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))


def log(level, msg):
    getattr(logger, level, logger.info)(msg)


# ---------------------------------------------------------------- args/config
# --config / KEEPTHESCRIPTFLOW_CONFIG exist only so the VM test can point
# the server at test/config-test.json. The laptop launcher never passes
# it, so the laptop always uses config.json next to server.py.
_parser = argparse.ArgumentParser(description="KeepTheScriptFlow — "
                                              "scripts, one page.")
_parser.add_argument("--host", default=None)
_parser.add_argument("--port", type=int, default=None)
_parser.add_argument("--config",
                     default=os.environ.get("KEEPTHESCRIPTFLOW_CONFIG", ""))
_parser.add_argument("--generate-allowlist", action="store_true",
                     help="write scripts.json from the scan, then exit")
_parser.add_argument("--generate-embeddings", action="store_true",
                     help="write scripts-embeddings.json, then exit")
ARGS = _parser.parse_args()
CONFIG_PATH = Path(ARGS.config) if ARGS.config else HERE / "config.json"


def load_config():
    """Load config.json. Returns (config dict, list of warnings). Never raises."""
    warnings = []
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, [f"config file not found at {CONFIG_PATH}"]
    except json.JSONDecodeError as exc:
        return {}, [f"config file is not valid JSON: {exc}"]
    except OSError as exc:
        return {}, [f"config file could not be read: {exc}"]
    if not isinstance(raw, dict):
        return {}, ["config file must contain one JSON object"]
    return raw, warnings


CONFIG, CONFIG_WARNINGS = load_config()
for warning in CONFIG_WARNINGS:
    log("warning", warning)
HOST = ARGS.host or str(CONFIG.get("host", "127.0.0.1"))
PORT = ARGS.port or int(CONFIG.get("port", 8422))
REFRESH_SECONDS = int(CONFIG.get("refresh_seconds", 60))
RUN_TIMEOUT = int(CONFIG.get("run_timeout_seconds", 300))
EXTENSIONS = {str(e).lower() for e in CONFIG.get("extensions",
                                                 [".ps1", ".cmd", ".bat"])}
MAX_VIEW_CHARS = int(CONFIG.get("max_view_chars", 200_000))
MAX_OUT_CHARS = int(CONFIG.get("max_output_chars", 8000))

# Runner commands, by extension. A runner is an argv prefix; the script
# path is appended as the last argument. Defaults are the Windows
# runners. config "runner_overrides" maps an extension to a different
# argv prefix — used ONLY by the VM test to point at shim executables
# (see test/). The laptop config leaves it empty.
DEFAULT_RUNNERS = {
    ".ps1": ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
    ".cmd": ["cmd", "/c"],
    ".bat": ["cmd", "/c"],
}
RUNNERS = dict(DEFAULT_RUNNERS)
for _ext, _argv in (CONFIG.get("runner_overrides") or {}).items():
    if isinstance(_argv, list) and _argv:
        _argv = list(_argv)
        # A relative runner path is resolved against this folder, so the
        # server works no matter which directory it was started from.
        if not os.path.isabs(_argv[0]):
            _argv[0] = str(HERE / _argv[0])
        RUNNERS[str(_ext).lower()] = _argv


# ---------------------------------------------------------------- router
# The local router (Phase 1): plain-words requests -> one script.
# Routing order: exact keyword/alias match, then embeddings cosine
# similarity (nomic-embed-text via Ollama, vectors pre-computed into
# scripts-embeddings.json), then ONE structured-output brain call as a
# tie-breaker. The brain is used ONLY for that tie-breaker call, and
# only the user's sentence + the script list/descriptions go to it —
# never script contents, file listings, or script output.
BRAIN = CONFIG.get("brain") or {}
BRAIN_PROVIDER = str(BRAIN.get("provider", "ollama")).lower()
BRAIN_BASE_URL = str(BRAIN.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
BRAIN_MODEL = str(BRAIN.get("model", "llama3.2:3b"))
BRAIN_API_KEY_ENV = str(BRAIN.get("api_key_env", "KTSF_BRAIN_API_KEY"))
EMBED = CONFIG.get("embed") or {}
EMBED_PROVIDER = str(EMBED.get("provider", "ollama")).lower()
EMBED_BASE_URL = str(EMBED.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
EMBED_MODEL = str(EMBED.get("model", "nomic-embed-text"))
EMBEDDINGS_FILE = HERE / str(EMBED.get("embeddings_file",
                                       "scripts-embeddings.json"))
ALLOWLIST_FILE = HERE / str(CONFIG.get("allowlist_file", "scripts.json"))
ROUTER_CFG = CONFIG.get("router") or {}
EMBED_ACCEPT = float(ROUTER_CFG.get("embed_accept", 0.55))
EMBED_MARGIN = float(ROUTER_CFG.get("embed_margin", 0.08))
LLM_MIN_CONF = float(ROUTER_CFG.get("llm_min_confidence", 0.6))
CONFIRM_TIMEOUT = int(ROUTER_CFG.get("confirm_timeout_seconds", 60))
LLM_TIMEOUT = int(ROUTER_CFG.get("llm_timeout_seconds", 120))
RUNS_LOG_DIR = HERE / str(CONFIG.get("runs_log_dir", "logs"))
RUNS_LOG_PATH = RUNS_LOG_DIR / "runs.jsonl"

# Pending mutating runs: run_id -> dict. Guarded by PENDING_LOCK;
# entries expire CONFIRM_TIMEOUT seconds after creation.
PENDING = {}
PENDING_LOCK = threading.Lock()

# Cached embeddings file: {"mtime": float|None, "data": dict}.
_EMBED_CACHE = {"mtime": None, "data": {}}
_EMBED_CACHE_LOCK = threading.Lock()
_RUN_LOG_LOCK = threading.Lock()

# Recents + favourites: {script_id: {"runs": int, "last_run": str,
# "pinned": bool}}. The file lives next to the allowlist (so the test
# config keeps its own in test/). "runs" counts completed executions
# (auto-run or confirmed); "pinned" is a user star. The router ranks
# fuzzy candidates by fuzzy score x (1 + log10(1 + runs)), so scripts
# the user runs often rise to the top — without ever hiding a script
# that has never run (runs=0 keeps its raw score).
RECENTS_FILE = ALLOWLIST_FILE.parent / "recents.json"
_RECENTS_LOCK = threading.Lock()


# ---------------------------------------------------------------- activity
# What Kip is doing right now, for the page's live character. In-memory
# only, never persisted. The page polls GET /api/activity every ~2 s
# and animates Kip + the status line from it. States: idle, thinking,
# running, waiting, done, error. Fields are plain display strings /
# numbers the page renders — never a token, never script output.
ACTIVITY = {
    "state": "idle",
    "doing": "Waiting",
    "detail": "Ask me anything or tap a script.",
    "script_id": None,
    "script_name": None,
    "ask_text": None,
    "exit_code": None,
    "elapsed_s": None,
    "updated_at": None,
}
_ACTIVITY_LOCK = threading.Lock()


def _activity_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def set_activity(state, doing, detail, script_id=None, script_name=None,
                 ask_text=None, exit_code=None, elapsed_s=None):
    """Record what Kip is doing. Never raises."""
    with _ACTIVITY_LOCK:
        ACTIVITY.update({
            "state": state, "doing": doing, "detail": detail,
            "script_id": script_id, "script_name": script_name,
            "ask_text": ask_text, "exit_code": exit_code,
            "elapsed_s": elapsed_s, "updated_at": _activity_stamp(),
        })


def activity_snapshot():
    """A copy of the current activity dict."""
    with _ACTIVITY_LOCK:
        return dict(ACTIVITY)


def _script_detail(script_id):
    """One-line description for a script id, from the scan (or '')."""
    scripts, _warnings = scan_scripts()
    entry = next((s for s in scripts if s["id"] == script_id), None)
    return (entry or {}).get("description") or ""


def _activity_running(script_id):
    """Kip is running a script: state 'running' + a human detail."""
    name = Path(script_id).name
    desc = _script_detail(script_id)
    detail = f"Running {name}" + (f" — {desc}" if desc else "") + "."
    set_activity("running", f"Running {name}", detail,
                 script_id=script_id, script_name=name)


def _activity_for_run(script_id, payload):
    """Kip finished a run: 'done' on exit 0, 'error' otherwise."""
    name = Path(script_id).name
    elapsed = payload.get("elapsed_s")
    code = payload.get("exit_code")
    if payload.get("timed_out"):
        set_activity(
            "error", f"{name} timed out",
            f"{name} ran past the {RUN_TIMEOUT} s limit and was stopped.",
            script_id=script_id, script_name=name,
            exit_code=code, elapsed_s=elapsed)
    elif payload.get("ok"):
        set_activity(
            "done", f"Finished {name}",
            f"Finished {name} in {elapsed} s, exit {code}.",
            script_id=script_id, script_name=name,
            exit_code=code, elapsed_s=elapsed)
    else:
        set_activity(
            "error", f"{name} failed",
            f"{name} finished in {elapsed} s, exit {code} — "
            "see Run output below.",
            script_id=script_id, script_name=name,
            exit_code=code, elapsed_s=elapsed)


ACTIVITY["updated_at"] = _activity_stamp()


def load_recents():
    """The recents dict, or {} when the file is missing/unreadable."""
    try:
        data = json.loads(RECENTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_recents(recents):
    """Write recents atomically (temp file + rename). Never raises."""
    try:
        tmp = RECENTS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(recents, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, RECENTS_FILE)
    except OSError as exc:
        log("warning", f"could not save recents: {exc}")


def record_run(script_id):
    """Count one completed execution (runs += 1, last_run = now)."""
    with _RECENTS_LOCK:
        recents = load_recents()
        entry = recents.get(script_id) or {}
        entry["runs"] = int(entry.get("runs") or 0) + 1
        entry["last_run"] = datetime.datetime.now(
            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry["pinned"] = bool(entry.get("pinned"))
        recents[script_id] = entry
        save_recents(recents)


def recents_multiplier(script_id, recents=None):
    """1 + log10(1 + runs): the ranking boost for a script the user
    runs often. 1.0 for a never-run script, 2.0 at 9 runs, 3.0 at 99."""
    if recents is None:
        recents = load_recents()
    runs = int((recents.get(script_id) or {}).get("runs") or 0)
    return 1.0 + math.log10(1 + runs)


# ---------------------------------------------------------------- fuzzy
# Fuzzy matching (Flow-Launcher style, stdlib difflib). Runs BEFORE
# embeddings: most typed requests match here, zero model cost.
# The acceptance threshold applies to the RAW score; recents only
# reorders candidates (a 0.46 can never become a match just because
# the script ran often).
FUZZY_ACCEPT = float(ROUTER_CFG.get("fuzzy_accept", 0.6))
FUZZY_MARGIN = float(ROUTER_CFG.get("fuzzy_margin", 0.08))


def _fuzzy_candidate_score(query, cand):
    """(score 0..1, matched_text) for one candidate text. Best of:
    whole-string ratio; substring — the typed text inside a longer
    name, or a full name inside a longer request, scaled so a short
    word inside a long request scores below the threshold; and acronym
    initials ("clh" matches "check laptop health")."""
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


def fuzzy_scores(query, allow, recents=None):
    """[(effective, raw, script_id, best_text)] sorted by effective
    desc, for every script with raw >= 0.3 (below that it is noise).
    Effective = raw x (1 + log10(1 + runs)): recents reorder, they do
    not lower the acceptance bar."""
    if recents is None:
        recents = load_recents()
    normalized = _normalize_text(query)
    scored = []
    for entry in allow:
        texts = {entry["name"], " ".join(_stem_words(entry["name"])),
                 entry["description"]}
        texts.update(entry["aliases"])
        texts.update(entry["examples"])
        best, best_text = 0.0, ""
        for cand in texts:
            cand = _normalize_text(cand)
            if not cand:
                continue
            score, _ = _fuzzy_candidate_score(normalized, cand)
            if score > best:
                best, best_text = score, cand
        if best >= 0.3:
            eff = best * recents_multiplier(entry["id"], recents)
            scored.append((eff, best, entry["id"], best_text))
    scored.sort(key=lambda s: (-s[0], s[2]))
    return scored


def load_scan_folders():
    """Normalise the config's scan_folders into a list of dicts with
    absolute Path roots. Labels must be unique and must not contain '/'
    (the label is the first segment of every script id)."""
    folders = []
    warnings = []
    seen_labels = set()
    raw = CONFIG.get("scan_folders") or []
    if not isinstance(raw, list):
        return folders, ["config 'scan_folders' is not a list"]
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict) or not entry.get("path"):
            warnings.append(f"scan folder #{i} has no path — skipped")
            continue
        label = str(entry.get("label") or Path(entry["path"]).name)
        if "/" in label or "\\" in label or not label:
            warnings.append(f"scan folder #{i} has a bad label "
                            f"'{label}' — skipped")
            continue
        if label in seen_labels:
            warnings.append(f"duplicate scan-folder label '{label}' — skipped")
            continue
        seen_labels.add(label)
        root = Path(entry["path"])
        if not root.is_absolute():
            root = HERE / root
        folders.append({"path": root,
                        "recursive": bool(entry.get("recursive", True)),
                        "label": label})
    return folders, warnings


SCAN_FOLDERS, SCAN_FOLDER_WARNINGS = load_scan_folders()
for warning in SCAN_FOLDER_WARNINGS:
    log("warning", warning)


# ---------------------------------------------------------------- scanning
_MARKER_RE = re.compile(r"^ktsf:\s*(read-only|mutating)\s*$", re.IGNORECASE)


def _comment_text(raw_line, suffix):
    """The text of a comment line, or None if the line is not a comment.
    Strips '#', '<#', 'REM', '::' prefixes."""
    s = raw_line.strip()
    if suffix == ".ps1":
        if s.startswith("<#"):
            return s[2:].strip()
        if s.startswith("#"):
            return s.lstrip("#").strip(" -")
        return None
    if s.upper().startswith("REM"):
        return s[3:].strip(" -:")
    if s.startswith("::"):
        return s[2:].strip(" -:")
    return None


def parse_header(path, suffix):
    """(description, risk) from a script's header comment.

    Description is the first meaningful comment line. Risk is
    'read-only' only when a '# ktsf: read-only' marker (or the REM /
    '::' equivalent) appears in the first ~40 lines — anything else,
    including no marker at all, is 'mutating' (fail closed: ask
    first). Marker lines are never used as the description. The scan
    keeps looking past the description for a marker, so the marker
    may sit on the line after the description. Never raises."""
    description = ""
    risk = "mutating"
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return description, risk
    in_block = False
    for raw_line in text.splitlines()[:40]:
        s = raw_line.strip()
        if not s:
            continue
        if suffix == ".ps1":
            if in_block:
                if s.startswith("#>"):
                    in_block = False
                else:
                    m = _MARKER_RE.match(s)
                    if m:
                        risk = m.group(1).lower()
                    elif not description and not set(s) <= set("-= "):
                        description = s[:200]
                continue
            if s.startswith("<#"):
                in_block = True
                rest = s[2:].strip()
                if rest:
                    m = _MARKER_RE.match(rest)
                    if m:
                        risk = m.group(1).lower()
                    elif not description and not set(rest) <= set("-= "):
                        description = rest[:200]
                continue
            if s.startswith("#"):
                comment = s.lstrip("#").strip(" -")
                m = _MARKER_RE.match(comment)
                if m:
                    risk = m.group(1).lower()
                elif not description and comment \
                        and not set(comment) <= set("-= "):
                    description = comment[:200]
                continue
            # First real code line: stop looking for a description.
            return description, risk
        # .cmd / .bat
        comment = _comment_text(raw_line, suffix)
        if comment is None:
            if not description:
                return description, risk
            continue
        m = _MARKER_RE.match(comment)
        if m:
            risk = m.group(1).lower()
        elif not description and comment and not set(comment) <= set("-= "):
            description = comment[:200]
    return description, risk


def extract_description(path, suffix):
    """First meaningful header comment of a script, or ''."""
    return parse_header(path, suffix)[0]


def extract_risk(path, suffix):
    """'read-only' only with an explicit ktsf marker; else 'mutating'."""
    return parse_header(path, suffix)[1]


def scan_scripts():
    """Walk the configured folders. Returns (scripts, warnings).

    A script id is '<label>/<relative path>' — the label keeps ids
    unique when two folders hold the same filename. The scan runs on
    every request, so adding a script needs no server restart."""
    scripts = []
    warnings = []
    seen_ids = set()
    for folder in SCAN_FOLDERS:
        root = folder["path"]
        label = folder["label"]
        if not root.is_dir():
            warnings.append(f"scan folder not found: {root}")
            continue
        try:
            root_resolved = root.resolve()
        except OSError as exc:
            warnings.append(f"scan folder unreadable: {root} ({exc})")
            continue
        if folder["recursive"]:
            paths = sorted(root_resolved.rglob("*"))
        else:
            paths = sorted(root_resolved.iterdir())
        for p in paths:
            if not p.is_file():
                continue
            suffix = p.suffix.lower()
            if suffix not in EXTENSIONS:
                continue
            try:
                rel = p.relative_to(root_resolved)
            except ValueError:
                continue
            script_id = f"{label}/{rel.as_posix()}"
            if script_id in seen_ids:
                warnings.append(f"duplicate script id {script_id} — skipped")
                continue
            seen_ids.add(script_id)
            try:
                st = p.stat()
            except OSError:
                continue
            modified = datetime.datetime.fromtimestamp(
                st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            description, risk = parse_header(p, suffix)
            entry = {
                "id": script_id,
                "name": p.name,
                "folder": label,
                "size": st.st_size,
                "modified": modified,
                "description": description,
                "extension": suffix,
                "path": str(p),
                "risk": risk,
            }
            entry["aliases"] = derive_aliases(entry)
            entry["examples"] = derive_examples(entry)
            scripts.append(entry)
    scripts.sort(key=lambda s: (s["folder"].lower(), s["name"].lower()))
    return scripts, warnings


def find_script(script_id):
    """Resolve an id back to a file on disk. Returns a Path, or None.

    The id is '<label>/<relative path>'. The resolved path must stay
    inside its scan root, must be a file, and must have an allowed
    extension — so a crafted id (e.g. '../server.py') can never escape
    the scan folders."""
    if not isinstance(script_id, str) or "/" not in script_id:
        return None
    label, _, rel = script_id.partition("/")
    if not label or not rel or rel.startswith("/"):
        return None
    folder = None
    for entry in SCAN_FOLDERS:
        if entry["label"] == label:
            folder = entry
            break
    if folder is None:
        return None
    root = folder["path"]
    if not root.is_dir():
        return None
    try:
        root_resolved = root.resolve()
        candidate = (root_resolved / rel).resolve()
    except (OSError, ValueError):
        return None
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None  # escapes the scan folder
    if not candidate.is_file():
        return None
    if candidate.suffix.lower() not in EXTENSIONS:
        return None
    return candidate


# ---------------------------------------------------------------- router
# Allowlist, embeddings, brain, routing, pending confirmations, run log.
# The allowlist is generated from the scan (build_allowlist) — the
# router validates every script_id against it server-side, so nothing
# outside it can ever run through /api/ask. scripts.json is the
# persisted snapshot of that allowlist, written by
# --generate-allowlist; scripts-embeddings.json holds the pre-computed
# vectors, written by --generate-embeddings.


def _stem_words(name):
    """Split a script filename stem into lowercase words."""
    stem = Path(name).stem
    stem = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", stem) if w]


def derive_aliases(script):
    """Phrases that keyword-match this script: the full filename and
    multi-word phrases built from the stem. Single common words are
    listed too (they describe the script) but _keyword_matches only
    ever matches multi-word phrases and full names — a lone word like
    'fail' must not hijack unrelated requests."""
    words = _stem_words(script["name"])
    spaced = " ".join(words)
    aliases = {script["name"].lower(), spaced,
               "run " + spaced, "run the " + spaced + " script",
               "run " + script["name"].lower()}
    return sorted(aliases)


def derive_examples(script):
    """Template utterances for the embedding text (5-10). They are
    templates, not a claim about what the user will say — the real
    utterances accumulate in the run log and can replace these later."""
    words = _stem_words(script["name"])
    spaced = " ".join(words)
    name = script["name"]
    return [f"run {name}",
            f"run the {spaced} script",
            f"run {spaced}",
            spaced,
            f"please run {spaced}",
            f"start {spaced}",
            f"execute {spaced}",
            f"do {spaced}"]


def embedding_text(entry):
    """The text embedded for one script: name + stem words +
    description + example utterances."""
    words = _stem_words(entry["name"])
    parts = [entry["name"], " ".join(words), entry["description"]]
    parts.extend(entry["examples"])
    return " ".join(p for p in parts if p)


def build_allowlist(scripts):
    """The allowlist, generated from a scan: one entry per script with
    id, path, description, risk, aliases, and examples."""
    return [{"id": s["id"],
             "path": s.get("path", ""),
             "name": s["name"],
             "description": s["description"],
             "risk": s["risk"],
             "aliases": s["aliases"],
             "examples": s["examples"]} for s in scripts]


def generate_allowlist():
    """Write scripts.json from the current scan. Returns the entries."""
    scripts, warnings = scan_scripts()
    allow = build_allowlist(scripts)
    ALLOWLIST_FILE.write_text(json.dumps(allow, indent=2) + "\n",
                              encoding="utf-8")
    for w in warnings:
        print(f"warning: {w}")
    print(f"wrote {ALLOWLIST_FILE} ({len(allow)} script(s))")
    return allow


def _normalize_text(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def cosine(a, b):
    """Cosine similarity of two equal-length float lists (pure
    Python). 0.0 for zero vectors or mismatched lengths."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def load_embeddings():
    """(vectors, vocabulary) from the embeddings file, mtime-cached.
    Returns ({}, None) when the file is missing or unreadable —
    embedding routing is then skipped, not fatal."""
    try:
        mtime = EMBEDDINGS_FILE.stat().st_mtime
    except OSError:
        return {}, None
    with _EMBED_CACHE_LOCK:
        if _EMBED_CACHE["mtime"] == mtime:
            data = _EMBED_CACHE["data"]
        else:
            try:
                data = json.loads(EMBEDDINGS_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}, None
            if not isinstance(data, dict):
                return {}, None
            _EMBED_CACHE["mtime"] = mtime
            _EMBED_CACHE["data"] = data
    vectors = data.get("vectors") or {}
    if not isinstance(vectors, dict):
        return {}, None
    return vectors, data.get("vocabulary")


# Words dropped from the test-stub vectors only: they appear in every
# script's template examples, so they carry no signal. (The real
# nomic-embed-text provider needs no stopwords.)
_STUB_STOPWORDS = {"the", "a", "an", "to", "and", "or", "of", "for",
                   "in", "on", "is", "it", "my", "me", "this"}


def _stub_vocabulary(allow):
    vocab = set()
    for entry in allow:
        for word in _normalize_text(embedding_text(entry)).split():
            if word not in _STUB_STOPWORDS:
                vocab.add(word)
    return sorted(vocab)


def _stub_vector(text, vocabulary):
    words = {w for w in _normalize_text(text).split()
             if w not in _STUB_STOPWORDS}
    return [1.0 if w in words else 0.0 for w in vocabulary]


def embed_text(text, allow=None):
    """One embedding for `text`, via the configured provider.
    Ollama: POST /api/embed (nomic-embed-text). 'stub': a deterministic
    bag-of-words vector over the allowlist vocabulary — test-only, so
    the router's embedding path can be VM-tested without a real
    Ollama. Raises on failure; callers fall back."""
    if EMBED_PROVIDER == "stub":
        _vectors, vocabulary = load_embeddings()
        if not vocabulary:
            vocabulary = _stub_vocabulary(allow or [])
        return _stub_vector(text, vocabulary)
    payload = json.dumps({"model": EMBED_MODEL, "input": text}).encode("utf-8")
    req = urllib.request.Request(EMBED_BASE_URL + "/api/embed", data=payload,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    vec = (data.get("embeddings") or [None])[0]
    if not isinstance(vec, list) or not vec:
        raise ValueError("embed provider returned no vector")
    return [float(x) for x in vec]


def generate_embeddings():
    """Embed every allowlisted script's embedding text and write
    scripts-embeddings.json. Returns the vectors dict."""
    scripts, warnings = scan_scripts()
    allow = build_allowlist(scripts)
    vectors = {}
    vocabulary = None
    if EMBED_PROVIDER == "stub":
        vocabulary = _stub_vocabulary(allow)
    for entry in allow:
        vectors[entry["id"]] = embed_text(embedding_text(entry), allow)
    data = {"provider": EMBED_PROVIDER, "model": EMBED_MODEL,
            "vectors": vectors}
    if vocabulary is not None:
        data["vocabulary"] = vocabulary
    EMBEDDINGS_FILE.write_text(json.dumps(data) + "\n", encoding="utf-8")
    for w in warnings:
        print(f"warning: {w}")
    print(f"wrote {EMBEDDINGS_FILE} ({len(vectors)} vector(s), "
          f"provider {EMBED_PROVIDER})")
    return vectors


ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "script_id": {"type": "string"},
        "confidence": {"type": "number"},
        "needs_confirmation": {"type": "boolean"},
        "reply": {"type": "string"},
    },
    "required": ["script_id", "confidence", "reply"],
}


def _brain_post_json(url, payload, headers, timeout):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def brain_route(text, allow):
    """ONE structured-output call to the configured brain, asking it to
    pick a script id (or 'none'). Only the user's sentence and the
    script list/descriptions are sent — never script contents, file
    listings, or script output. Returns a validated dict, or None when
    the brain is unreachable or its answer fails validation twice
    (callers then fall back to a clarification). Never raises, never
    logs the API key."""
    lines = ["Scripts (id: one-line description):"]
    for entry in allow:
        desc = entry["description"] or "(no description)"
        lines.append(f"- {entry['id']}: {desc}")
    lines.append("")
    lines.append(f"Request: {text}")
    lines.append('Reply with JSON only: {"script_id": "<id or none>", '
                 '"confidence": 0.0-1.0, "needs_confirmation": true/false, '
                 '"reply": "<one short sentence>"}')
    prompt = "\n".join(lines)
    system = ("You route plain-words requests to exactly one script from "
              "the list, or \"none\" when no script fits. Reply with JSON "
              "only, matching the schema. Never invent a script id.")
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": prompt}]
    allowed = {e["id"] for e in allow}
    for attempt in range(2):
        try:
            if BRAIN_PROVIDER == "openai_compatible":
                key = os.environ.get(BRAIN_API_KEY_ENV, "")
                if not key:
                    log("warning", "brain: openai_compatible provider but "
                                   f"{BRAIN_API_KEY_ENV} is not set")
                    return None
                headers = {"Content-Type": "application/json",
                           "Authorization": "Bearer " + key}
                payload = {"model": BRAIN_MODEL, "messages": messages,
                           "temperature": 0,
                           "response_format": {
                               "type": "json_schema",
                               "json_schema": {"name": "ktsf_router",
                                               "schema": ROUTER_SCHEMA,
                                               "strict": True}}}
                try:
                    data = _brain_post_json(
                        BRAIN_BASE_URL + "/chat/completions", payload,
                        headers, LLM_TIMEOUT)
                except urllib.error.HTTPError as exc:
                    if exc.code != 400:
                        raise
                    # Provider does not support strict json_schema:
                    # retry once with plain JSON-object mode.
                    payload["response_format"] = {"type": "json_object"}
                    data = _brain_post_json(
                        BRAIN_BASE_URL + "/chat/completions", payload,
                        headers, LLM_TIMEOUT)
                content = data["choices"][0]["message"]["content"]
            else:  # ollama (default)
                payload = {"model": BRAIN_MODEL, "messages": messages,
                           "format": ROUTER_SCHEMA, "stream": False,
                           "options": {"temperature": 0}}
                data = _brain_post_json(BRAIN_BASE_URL + "/api/chat", payload,
                                        {"Content-Type": "application/json"},
                                        LLM_TIMEOUT)
                content = data["message"]["content"]
        except Exception as exc:
            log("warning", f"brain: routing call failed ({exc}) — falling back")
            return None
        try:
            answer = json.loads(content)
        except ValueError:
            log("warning", "brain: answer was not valid JSON — retrying once"
                  if attempt == 0 else "brain: answer was not valid JSON")
            if attempt == 0:
                messages.append({"role": "user",
                                 "content": "Your last answer was not valid "
                                            "JSON. Return only JSON matching "
                                            "the schema."})
                continue
            return None
        if not isinstance(answer, dict):
            return None
        script_id = answer.get("script_id")
        if script_id != "none" and script_id not in allowed:
            log("warning", "brain: answer named a script outside the "
                           "allowlist — rejected")
            if attempt == 0:
                messages.append({"role": "user",
                                 "content": "Your last answer named a script "
                                            "that is not in the list. Pick "
                                            "only from the list, or \"none\"."})
                continue
            return None
        try:
            confidence = float(answer.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        reply = answer.get("reply")
        if not isinstance(reply, str) or not reply:
            reply = ("Picked a script." if script_id != "none"
                     else "No script fits.")
        return {"script_id": script_id, "confidence": confidence,
                "needs_confirmation": bool(answer.get("needs_confirmation",
                                                      True)),
                "reply": reply[:300]}
    return None


def _keyword_matches(normalized, allow):
    """Exact keyword/alias matches. Only multi-word phrases and full
    filenames count — a lone word must not hijack unrelated requests.
    Returns [(script_id, phrase)] with the longest phrase first."""
    hay = " " + normalized + " "
    hits = []
    for entry in allow:
        best_len, best_phrase = 0, ""
        for alias in entry["aliases"]:
            # Normalize the alias the same way as the request: a
            # filename alias like "fail.cmd" becomes "fail cmd" and
            # matches the normalized text.
            alias = _normalize_text(alias)
            if " " not in alias \
                    and alias != _normalize_text(entry["name"]):
                continue  # single word: never a keyword match
            phrase = " " + alias + " "
            if phrase in hay and len(alias) > best_len:
                best_len, best_phrase = len(alias), alias
        if best_len:
            hits.append((best_len, entry["id"], best_phrase))
    hits.sort(key=lambda h: (-h[0], h[1]))
    return [(sid, phrase) for _, sid, phrase in hits]


def route_ask(text):
    """Route one plain-words request. Returns a dict with method,
    script_id (or None), confidence, candidates, reply, and (when a
    script matched) the allowlist entry. Order: keyword, embeddings,
    one LLM tie-breaker, then clarification. Never raises."""
    scripts, _warnings = scan_scripts()
    allow = build_allowlist(scripts)
    by_id = {e["id"]: e for e in allow}
    if not allow:
        return {"method": "none", "script_id": None, "confidence": 0.0,
                "candidates": [], "entry": None,
                "why": "No scripts configured",
                "reply": "No scripts are configured yet."}
    normalized = _normalize_text(text)
    matches = _keyword_matches(normalized, allow)
    if len(matches) == 1:
        sid, phrase = matches[0]
        return {"method": "keyword", "script_id": sid,
                "confidence": 1.0, "candidates": [],
                "entry": by_id[sid],
                "why": f"Keyword match on '{phrase}'",
                "reply": f"Matched {by_id[sid]['name']}."}
    if len(matches) > 1:
        cands = [{"script_id": sid, "confidence": 1.0,
                  "description": by_id[sid]["description"]}
                 for sid, _phrase in matches[:2]]
        return {"method": "clarification", "script_id": None,
                "confidence": 1.0, "candidates": cands, "entry": None,
                "why": "More than one keyword match",
                "reply": "That could be more than one script — "
                         "which one did you mean?"}
    # Fuzzy (zero model cost): accept the top candidate when its raw
    # score clears the threshold with a margin over the runner-up.
    # Recents reorder the ranking; they never lower the bar.
    fuzzy = fuzzy_scores(text, allow)
    if fuzzy:
        eff1, raw1, sid1, why1 = fuzzy[0]
        eff2 = fuzzy[1][0] if len(fuzzy) > 1 else 0.0
        if raw1 >= FUZZY_ACCEPT and eff1 - eff2 >= FUZZY_MARGIN:
            return {"method": "fuzzy", "script_id": sid1,
                    "confidence": round(raw1, 3), "candidates": [],
                    "entry": by_id[sid1],
                    "why": f"Fuzzy match {raw1:.2f} on '{why1}'",
                    "reply": f"Matched {by_id[sid1]['name']}."}
    # Embeddings.
    vectors, _vocab = load_embeddings()
    scored = []
    if vectors:
        try:
            query_vec = embed_text(text, allow)
        except Exception as exc:
            log("warning", f"router: embedding the request failed ({exc})")
            query_vec = None
        if query_vec is not None:
            for sid, vec in vectors.items():
                if sid in by_id:
                    scored.append((cosine(query_vec, vec), sid))
            scored.sort(key=lambda s: (-s[0], s[1]))
    if scored:
        top1, top2 = scored[0], scored[1] if len(scored) > 1 else (0.0, None)
        margin = top1[0] - top2[0]
        if top1[0] >= EMBED_ACCEPT and margin >= EMBED_MARGIN:
            return {"method": "embedding", "script_id": top1[1],
                    "confidence": round(top1[0], 3), "candidates": [],
                    "entry": by_id[top1[1]],
                    "why": f"Embedding similarity {top1[0]:.2f}",
                    "reply": f"Matched {by_id[top1[1]]['name']}."}
    # LLM tie-breaker (only when the embedding step did not settle it).
    answer = brain_route(text, allow)
    if answer is not None and answer["script_id"] != "none" \
            and answer["confidence"] >= LLM_MIN_CONF:
        return {"method": "llm", "script_id": answer["script_id"],
                "confidence": answer["confidence"], "candidates": [],
                "entry": by_id[answer["script_id"]],
                "why": answer["reply"],
                "reply": answer["reply"]}
    # Clarification: offer the top embedding candidates, if any scored.
    cands = [{"script_id": sid, "confidence": round(score, 3),
              "description": by_id[sid]["description"]}
             for score, sid in scored[:2] if score > 0]
    if cands:
        names = " or ".join(by_id[c["script_id"]]["name"] for c in cands)
        reply = ("I could not tell which script you mean — did you mean "
                 f"{names}?")
    else:
        reply = "I could not match that to any script."
    return {"method": "clarification", "script_id": None,
            "confidence": round(scored[0][0], 3) if scored else 0.0,
            "candidates": cands, "entry": None,
            "why": "No match — type a script number from the list",
            "reply": reply}


def log_run(entry):
    """Append one run record to logs/runs.jsonl. Never raises, never
    logs the token (callers pass only the fields listed here)."""
    record = {
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "request": str(entry.get("request", ""))[:500],
        "script_id": entry.get("script_id"),
        "method": entry.get("method", ""),
        "confidence": entry.get("confidence"),
        "confirmation": entry.get("confirmation", ""),
        "exit_code": entry.get("exit_code"),
        "duration_s": entry.get("duration_s"),
        "run_id": entry.get("run_id"),
    }
    try:
        RUNS_LOG_DIR.mkdir(parents=True, exist_ok=True)
        with _RUN_LOG_LOCK:
            with open(RUNS_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
    except OSError as exc:
        log("warning", f"could not write run log: {exc}")
    # Count completed executions for recents (a run happened only
    # when an exit code exists — not for a refused or expired
    # confirmation).
    if entry.get("exit_code") is not None and entry.get("script_id"):
        record_run(entry["script_id"])


def sweep_expired_pending(now=None):
    """Expire pending confirmations older than CONFIRM_TIMEOUT. Logs
    each expired run once (confirmation 'expired')."""
    now = time.monotonic() if now is None else now
    expired = []
    with PENDING_LOCK:
        for run_id, pending in list(PENDING.items()):
            if now - pending["created"] > CONFIRM_TIMEOUT:
                expired.append((run_id, PENDING.pop(run_id)))
    for run_id, pending in expired:
        log_run({"request": pending["text"], "script_id": pending["script_id"],
                 "method": pending["method"],
                 "confidence": pending["confidence"],
                 "confirmation": "expired", "exit_code": None,
                 "duration_s": None, "run_id": run_id})
    return expired


# ---------------------------------------------------------------- running
def run_script(script_id, path):
    """Run one script, by its resolved path. Returns (http_status, payload).

    The command comes from the runner table + the resolved path only —
    never from the request body. The run happens in the script's own
    folder (cwd), matching a double-click. stdout/stderr are capped so
    a chatty script cannot blow up the response."""
    suffix = path.suffix.lower()
    prefix = RUNNERS.get(suffix)
    if prefix is None:
        return 400, {"ok": False,
                     "error": f"no runner configured for {suffix} scripts"}
    argv = list(prefix) + [str(path)]
    started = time.monotonic()
    log("info", f"run {script_id}: starting (timeout {RUN_TIMEOUT} s)")
    try:
        proc = subprocess.run(argv, cwd=str(path.parent),
                              capture_output=True, text=True,
                              timeout=RUN_TIMEOUT, errors="replace")
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        log("warning", f"run {script_id}: timed out after {RUN_TIMEOUT} s")
        return 200, {"ok": False, "name": script_id, "exit_code": None,
                     "timed_out": True,
                     "elapsed_s": round(time.monotonic() - started, 1),
                     "stdout": (out or "")[-MAX_OUT_CHARS:],
                     "stderr": (err or "")[-MAX_OUT_CHARS:]}
    except FileNotFoundError:
        log("warning", f"run {script_id}: runner not found: {argv[0]}")
        return 500, {"ok": False,
                     "error": f"runner not found: {argv[0]} — is it on PATH?"}
    except OSError as exc:
        log("warning", f"run {script_id}: could not start runner: {exc}")
        return 500, {"ok": False, "error": f"could not start runner: {exc}"}
    elapsed = round(time.monotonic() - started, 1)
    log("info", f"run {script_id}: exit {proc.returncode} in {elapsed} s")
    return 200, {"ok": proc.returncode == 0, "name": script_id,
                 "exit_code": proc.returncode, "timed_out": False,
                 "elapsed_s": elapsed,
                 "stdout": (proc.stdout or "")[-MAX_OUT_CHARS:],
                 "stderr": (proc.stderr or "")[-MAX_OUT_CHARS:]}


# ---------------------------------------------------------------- http api
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep stdout for our own log lines only
        pass

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        """Bearer-token check (constant time). Never logs the token."""
        auth = self.headers.get("Authorization") or ""
        scheme, _, presented = auth.partition(" ")
        return (scheme.lower() == "bearer"
                and hmac.compare_digest(presented.strip(), AUTH_TOKEN))

    def _require_auth(self):
        """Send 401 unless authorized. Returns True if authorized."""
        if self._authorized():
            return True
        body = b'{"error":"unauthorized"}'
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_GET(self):
        split = urlsplit(self.path)
        if split.path in ("/", "/index.html"):
            try:
                body = INDEX_PATH.read_bytes()
            except OSError:
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"index.html is missing next to server.py")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif split.path == "/api/scripts":
            scripts, warnings = scan_scripts()
            vectors, _vocab = load_embeddings()
            self._send_json(200, {
                "program": "KeepTheScriptFlow",
                "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "refresh_seconds": REFRESH_SECONDS,
                "config_warnings": CONFIG_WARNINGS + SCAN_FOLDER_WARNINGS,
                "scan_warnings": warnings,
                "router": {"embeddings": len(vectors),
                           "brain_provider": BRAIN_PROVIDER,
                           "brain_model": BRAIN_MODEL},
                "scripts": scripts,
            })
        elif split.path == "/api/recents":
            self._send_json(200, {"recents": load_recents()})
        elif split.path == "/api/activity":
            # What Kip is doing right now (state, doing, detail, last
            # run) — public and read-only, for the page's live
            # character. The page polls it every ~2 s.
            self._send_json(200, activity_snapshot())
        elif split.path == "/api/script":
            name = parse_qs(split.query).get("name", [""])[0]
            path = find_script(name)
            if path is None:
                self._send_json(404, {"error": "unknown script"})
                return
            try:
                content = path.read_text(encoding="utf-8-sig",
                                         errors="replace")
            except OSError as exc:
                self._send_json(500, {"error": f"could not read script: {exc}"})
                return
            truncated = len(content) > MAX_VIEW_CHARS
            if truncated:
                content = content[:MAX_VIEW_CHARS]
            scripts, _ = scan_scripts()
            meta = next((s for s in scripts if s["id"] == name), None)
            payload = {"id": name,
                       "name": path.name,
                       "content": content,
                       "truncated": truncated}
            if meta is not None:
                payload.update({k: meta[k] for k in
                                ("folder", "size", "modified",
                                 "description", "extension")})
            self._send_json(200, payload)
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        split = urlsplit(self.path)
        if split.path not in ("/api/run", "/api/ask", "/api/confirm",
                              "/api/pin"):
            self._send_json(404, {"error": "not found"})
            return
        # Every POST mutates (runs a script, starts one, or changes a
        # pin) — the token is required on all of them, same as /api/run
        # before.
        if not self._require_auth():
            log("warning", "unauthorized POST attempt from "
                           f"{self.client_address[0]}")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            self._send_json(400, {"ok": False,
                                  "error": "expected a JSON body"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"ok": False,
                                  "error": "request body is not valid JSON"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False,
                                  "error": "request body must be a "
                                           "JSON object"})
            return
        if split.path == "/api/run":
            self._handle_run(body)
        elif split.path == "/api/ask":
            self._handle_ask(body)
        elif split.path == "/api/pin":
            self._handle_pin(body)
        else:
            self._handle_confirm(body)

    def _handle_pin(self, body):
        """Star/unstar a script. Token-gated; the id must be in the
        allowlist, so a client cannot pin (or invent) an arbitrary id."""
        script_id = body.get("script_id")
        pinned = body.get("pinned")
        if not isinstance(script_id, str) or not script_id \
                or not isinstance(pinned, bool):
            self._send_json(400, {"ok": False,
                                  "error": 'expected {"script_id": "...", '
                                           '"pinned": true/false}'})
            return
        scripts, _warnings = scan_scripts()
        if script_id not in {s["id"] for s in build_allowlist(scripts)}:
            self._send_json(404, {"ok": False, "error": "unknown script"})
            return
        with _RECENTS_LOCK:
            recents = load_recents()
            entry = dict(recents.get(script_id) or {})
            entry["runs"] = int(entry.get("runs") or 0)
            entry["pinned"] = pinned
            recents[script_id] = entry
            save_recents(recents)
        self._send_json(200, {"ok": True, "script_id": script_id,
                              "pinned": pinned, "entry": entry})

    def _handle_run(self, body):
        """Direct run by script id (the dashboard and widget list path).
        Token-gated and explicit, so it runs immediately and is logged
        as method 'direct', confirmation 'auto'."""
        if not body.get("name"):
            self._send_json(400, {"ok": False,
                                  "error": 'expected a JSON body '
                                           '{"name": "<script id>"}'})
            return
        path = find_script(body["name"])
        if path is None:
            self._send_json(404, {"ok": False, "error": "unknown script"})
            return
        _activity_running(body["name"])
        status, payload = run_script(body["name"], path)
        _activity_for_run(body["name"], payload)
        log_run({"request": body["name"], "script_id": body["name"],
                 "method": "direct", "confidence": 1.0,
                 "confirmation": "auto",
                 "exit_code": payload.get("exit_code"),
                 "duration_s": payload.get("elapsed_s"), "run_id": None})
        self._send_json(status, payload)

    def _handle_ask(self, body):
        """Plain-words request -> route -> run (read-only) or hold for
        confirmation (mutating)."""
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._send_json(400, {"ok": False,
                                  "error": 'expected {"text": "..."}'})
            return
        text = text.strip()
        sweep_expired_pending()
        set_activity("thinking", "Thinking…",
                     f"Matching “{text[:60]}” to the scripts.",
                     ask_text=text[:200])
        result = route_ask(text)
        script_id = result["script_id"]
        if script_id is None:
            set_activity("idle", "Waiting",
                         "I couldn't match that to any script — "
                         "type a script number from the list.",
                         ask_text=text[:200])
            self._send_json(200, {"ok": True, "matched": False,
                                  "method": result["method"],
                                  "confidence": result["confidence"],
                                  "candidates": result["candidates"],
                                  "reply": result["reply"]})
            return
        entry = result["entry"]
        # Typed plan for the confirmation dialog: the client shows
        # this, nothing else. args is always empty — the server never
        # takes arguments from the router or the brain, and a run
        # executes only the allowlisted script path. LLM text is a
        # "why" to display, never a command line.
        plan = {"script_id": script_id, "name": entry["name"],
                "why": result.get("why", ""),
                "mutating": entry["risk"] != "read-only", "args": []}
        needs_confirmation = entry["risk"] != "read-only"
        if not needs_confirmation:
            path = find_script(script_id)
            if path is None:
                self._send_json(404, {"ok": False,
                                      "error": "unknown script"})
                return
            _activity_running(script_id)
            status, payload = run_script(script_id, path)
            _activity_for_run(script_id, payload)
            log_run({"request": text, "script_id": script_id,
                     "method": result["method"],
                     "confidence": result["confidence"],
                     "confirmation": "auto",
                     "exit_code": payload.get("exit_code"),
                     "duration_s": payload.get("elapsed_s"), "run_id": None})
            self._send_json(status, {"ok": True, "matched": True,
                                     "method": result["method"],
                                     "script_id": script_id,
                                     "confidence": result["confidence"],
                                     "needs_confirmation": False,
                                     "plan": plan,
                                     "reply": result["reply"],
                                     "run": payload})
            return
        run_id = uuid.uuid4().hex[:12]
        with PENDING_LOCK:
            PENDING[run_id] = {"script_id": script_id, "text": text,
                               "method": result["method"],
                               "confidence": result["confidence"],
                               "created": time.monotonic()}
        set_activity("waiting", "Waiting on you",
                     f"Ready to run {entry['name']} — say the word.",
                     script_id=script_id, script_name=entry["name"],
                     ask_text=text[:200])
        self._send_json(200, {"ok": True, "matched": True,
                              "method": result["method"],
                              "script_id": script_id,
                              "confidence": result["confidence"],
                              "needs_confirmation": True,
                              "plan": plan,
                              "pending": True, "run_id": run_id,
                              "name": entry["name"],
                              "description": entry["description"],
                              "reply": f"Run {entry['name']}? — "
                                       f"{entry['description'] or 'no description'}"})

    def _handle_confirm(self, body):
        """Answer a pending mutating run. yes -> run it; no -> cancel;
        expired (past CONFIRM_TIMEOUT) -> 410. Each outcome is logged."""
        run_id = body.get("run_id")
        yes = body.get("yes")
        if not isinstance(run_id, str) or not run_id \
                or not isinstance(yes, bool):
            self._send_json(400, {"ok": False,
                                  "error": 'expected {"run_id": "...", '
                                           '"yes": true/false}'})
            return
        with PENDING_LOCK:
            pending = PENDING.pop(run_id, None)
        if pending is None:
            self._send_json(404, {"ok": False, "error": "unknown run id"})
            return
        base = {"request": pending["text"],
                "script_id": pending["script_id"],
                "method": pending["method"],
                "confidence": pending["confidence"], "run_id": run_id}
        if time.monotonic() - pending["created"] > CONFIRM_TIMEOUT:
            log_run({**base, "confirmation": "expired",
                     "exit_code": None, "duration_s": None})
            set_activity("idle", "Waiting",
                         "That confirmation expired — ask again "
                         "when you're ready.",
                         script_id=pending["script_id"])
            self._send_json(410, {"ok": False,
                                  "error": "confirmation expired"})
            return
        if not yes:
            log_run({**base, "confirmation": "no",
                     "exit_code": None, "duration_s": None})
            set_activity("idle", "Waiting",
                         f"Cancelled {pending['script_id']} — no worries.",
                         script_id=pending["script_id"])
            self._send_json(200, {"ok": True, "cancelled": True,
                                  "script_id": pending["script_id"]})
            return
        path = find_script(pending["script_id"])
        if path is None:
            self._send_json(404, {"ok": False, "error": "unknown script"})
            return
        _activity_running(pending["script_id"])
        status, payload = run_script(pending["script_id"], path)
        _activity_for_run(pending["script_id"], payload)
        log_run({**base, "confirmation": "yes",
                 "exit_code": payload.get("exit_code"),
                 "duration_s": payload.get("elapsed_s")})
        self._send_json(status, {"ok": True, "matched": True,
                                 "script_id": pending["script_id"],
                                 "run": payload})


def main():
    # Generation commands run without the server token (they only read
    # the scan folders and, for embeddings, the embed provider).
    if ARGS.generate_allowlist or ARGS.generate_embeddings:
        if ARGS.generate_allowlist:
            generate_allowlist()
        if ARGS.generate_embeddings:
            generate_embeddings()
        return
    # Auth guard: fail closed. Refuse to start without a token rather than
    # silently running unauthenticated on 0.0.0.0. See README.md.
    if not AUTH_TOKEN:
        print("ERROR: KEEPTHESCRIPTFLOW_TOKEN is not set — refusing to start "
              "unauthenticated. Set the env var in the launcher before "
              "starting the server (see README.md). Generate one with:\n"
              '  python -c "import secrets; print(secrets.token_urlsafe(32))"',
              file=sys.stderr)
        sys.exit(78)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    scripts, warnings = scan_scripts()
    log("info", f"KeepTheScriptFlow listening on http://{HOST}:{PORT} "
                f"({len(scripts)} script(s), "
                f"{len(CONFIG_WARNINGS) + len(SCAN_FOLDER_WARNINGS)} "
                f"config warning(s), {len(warnings)} scan warning(s))")
    print(f"Open http://{HOST}:{PORT} in a browser. "
          "Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("info", "KeepTheScriptFlow stopped.")
        server.shutdown()


if __name__ == "__main__":
    main()
