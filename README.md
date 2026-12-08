# KeepTheScriptFlow — scripts, one page

One dashboard for every script in the user's script folders: browse,
view (read-only), and run them from the laptop or the phone on home
Wi-Fi. Sibling of KeepTheTunnelFlow — same server pattern (Python
stdlib only, bearer token on the mutating endpoint, fail-closed),
adapted for running scripts instead of restarting tunnels.

Built Dec 8, 2026 on the VM only. Not deployed to the laptop yet —
deploy is a separate step (see "Deploy" below).

## Files

| File | What it is |
|---|---|
| `server.py` | The server (stdlib only), now with the local router. |
| `config.json` | Scan folders, port, timeouts, brain/embed/router settings. No secrets — ever. |
| `scripts.json` | The router's allowlist, generated from the scan (`--generate-allowlist`). Regenerate after adding/removing scripts. |
| `scripts-embeddings.json` | Pre-computed embeddings, one vector per script (`--generate-embeddings`). Regenerate with the allowlist. |
| `logs/runs.jsonl` | Append-only run log (request, script, method, confidence, confirmation, exit code, duration). Never the token. |
| `recents.json` | Recents + favourites, created at runtime next to the allowlist: `{runs, last_run, pinned}` per script. Never copied — the laptop builds its own. |
| `index.html` | The dashboard page. |
| `widget.pyw` | The floating desktop widget (Tkinter, stdlib only). |
| `start-widget.ps1` | Widget launcher (double-click, `pythonw`, no console window). |
| `start-keep-the-script-flow.ps1` | Server launcher (double-click). Loads the token file, pre-flight-checks it, starts the server. |
| `stop-keep-the-script-flow.ps1` | Stops the server by port (8422), including orphans. |
| `README.md` | This file. |
| `test/` | VM test only: fake scripts, runner shims, test config, `vm-test.py`, `widget-list-check.py`. Never ships to the laptop. |

Runtime files the widget creates next to itself (never copied, never
committed): `widget-position.json` (saved window position) and
`widget-scripts-cache.json` (last-known script list, metadata only —
never the token).

## How it works

- **Scan.** On every request the server walks the folders in
  `config.json` (`C:\Users\YOURNAME\Documents\Codex` top level only,
  plus `keep-the-tunnel-flow`, `laptop-control`, `mobilemcp`, and
  `local-ai-setup` recursively) for `*.ps1`, `*.cmd`, `*.bat`. Adding
  a script needs no server restart — it shows up on the next refresh.
  Each script gets an id `<folder>/<relative path>`, so the same
  filename in two folders stays distinct.
- **List.** `GET /api/scripts` returns name, folder, size, modified
  date, and a description taken from the script's header comment
  (`# ...` or a `<# ... #>` block for `.ps1`; `REM ...` / `:: ...`
  for `.cmd`/`.bat`). No description in the header means the field
  shows "—". It also returns, per script, `risk` (`read-only` only
  when the script declares `# ktsf: read-only` in its header — anything
  else is `mutating`), plus `aliases` and `examples` used by the
  router. `GET /api/scripts` also reports router info (how many
  embeddings are loaded, which brain provider/model is configured).
- **View.** `GET /api/script?name=<id>` returns the script's content,
  read-only, capped at 200,000 characters. The page never edits.
- **Run.** `POST /api/run` with JSON `{"name": "<id>"}` runs the one
  script, in its own folder, and returns stdout, stderr, exit code,
  and elapsed time. `.ps1` runs via
  `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <path>`;
  `.cmd`/`.bat` via `cmd /c <path>`. Each run has a timeout
  (`run_timeout_seconds`, default 300). Output is capped at 8,000
  characters per stream.
- **Safety.** The browser sends only an id; the path comes from the
  scan. A crafted id (for example `../server.py`) can never escape
  the scan folders — the server resolves it, checks it stays inside
  its folder, is a file, and has an allowed extension, and returns
  404 otherwise. The server runs scripts with its own account, so it
  runs only what that account can already run.

Target: **Python 3.11+ (the laptop has 3.11.0), Tkinter 8.6, stdlib
only** — no new dependencies. All four Python files parse under 3.11
(checked on the VM with `ast.parse(..., feature_version=(3, 11))`).

## Router — ask in plain words

`POST /api/ask` with `{"text": "..."}` routes a plain-words request
to one script, in this order:

1. **Keyword/alias.** An exact multi-word phrase or filename match
   (aliases are derived from the script name; a lone word never
   matches, so "fail" alone cannot hijack an unrelated request).
2. **Fuzzy.** Flow-Launcher-style scoring with stdlib `difflib`:
   whole-string ratio, substring (the typed text inside a longer
   name, or a full name inside a longer request — scaled so a short
   word inside a long request scores below the threshold), and
   acronym initials (`clh` matches `check laptop health`).
   Threshold about 0.6 with a margin over the runner-up. Most typed
   requests match here, zero model cost; embeddings only run after
   that. Candidates rank by fuzzy score x (1 + log10(1 + runs)) from
   `recents.json`, so scripts the user runs often rise to the top —
   recents reorder the ranking, they never lower the acceptance bar
   (a raw 0.46 can never become a match just because the script ran
   often).
3. **Embeddings.** Cosine similarity against the pre-computed vectors
   in `scripts-embeddings.json` (nomic-embed-text via Ollama
   `POST /api/embed`; pure-Python cosine). Accepts only when the top
   score clears the threshold *and* the margin over the second-best
   is wide enough.
4. **One LLM tie-breaker.** Only when the embedding margin is low,
   a single structured-output call (`format` = JSON schema,
   temperature 0) to the router model in `config.json` (default
   `llama3.2:3b`; `qwen3:4b` is the other candidate). The answer's
   `script_id` is validated against the allowlist server-side; anything
   outside it is rejected. If the brain is unreachable or its answer
   fails validation, the request falls back to a clarification.

The response always says which method was used and the confidence,
and carries a **typed plan** for the match:
`{script_id, name, why, mutating, args}` — `why` names the match
("Keyword match on 'run hello'", "Fuzzy match 0.94 on 'run hello'",
"Embedding similarity 0.55", or the LLM's one-line reply), `mutating`
comes from the script's risk (never from the LLM), and `args` is
always empty: the server never takes arguments from the router or
the brain, and a run executes only the allowlisted script path. LLM
text is a "why" to display, never a command line.
If nothing matches, it returns a clarification with the top 2
candidates or "none".

- **Read-only scripts run immediately.** A script is read-only only
  when it declares `# ktsf: read-only` in its header comment
  (`REM` / `::` equivalent for `.cmd`/`.bat`); anything else defaults
  to `mutating` and needs confirmation.
- **Mutating scripts wait.** `POST /api/ask` returns
  `needs_confirmation: true` with a `run_id`; `POST /api/confirm`
  with `{"run_id": "...", "yes": true/false}` runs it or cancels it.
  A pending run expires after 60 seconds
  (`router.confirm_timeout_seconds`) — confirming after that returns
  410 and the script does not run.
- **Allowlist.** `scripts.json` is generated from the scan
  (`python server.py --generate-allowlist`); each entry is
  `{id, path, description, risk, aliases, examples}`. The router
  validates every `script_id` against it, so nothing outside the scan
  can ever run through `/api/ask`. Regenerate after adding or removing
  scripts. `scripts-embeddings.json` is generated the same way
  (`python server.py --generate-embeddings`) — one vector per script
  from name + description + example utterances. Both commands need no
  token and only read the scan folders (plus the embed provider for
  the vectors).
- **Run log.** Every run is appended to `logs/runs.jsonl`: timestamp,
  request text, matched `script_id`, routing method, confidence,
  confirmation (`auto` / `yes` / `no` / `expired`), exit code,
  duration. Never the token. A completed run also bumps the script's
  count in `recents.json`.
- **Recents + favourites.** `GET /api/recents` returns
  `{runs, last_run, pinned}` per script (public, read-only).
  `POST /api/pin` with `{"script_id": "...", "pinned": true/false}`
  stars/un-stars a script (token required; the id must be in the
  allowlist). Pinned scripts sort to the top of the widget list.
- **Brain provider switch.** `config.json` has
  `"brain": {"provider": "ollama", "base_url":
  "http://127.0.0.1:11434", "model": "llama3.2:3b"}` — local and free
  by default. An optional `"openai_compatible"` provider takes
  `{"base_url", "model", "api_key_env": "KTSF_BRAIN_API_KEY"}`; the key
  comes from that environment variable **only**, never from
  `config.json`, never written to any file. The brain is used **only**
  for the tie-breaker routing call, and only the user's sentence plus
  the script list/descriptions go to it — never script contents, file
  listings, or script output. A Google API key can plug in here
  through any OpenAI-compatible endpoint, but local Ollama is the
  default and costs nothing; the key is only consulted when the
  embedding margin is low, so it is used rarely either way.

## Floating widget

`widget.pyw` (Tkinter, stdlib only) — a small frameless, always-on-top
window on the desktop, started with `start-widget.ps1` (`pythonw`,
no console window). Ctrl+Alt+K shows/hides it; drag it by the header;
its position is saved to `widget-position.json` next to it and clamped
to the current monitors on start so it never strands off-screen. The
header X quits; the menu offers Hide and Quit.

**The script list is the primary, failure-proof path.** On startup
the widget loads the full list from `GET /api/scripts` and shows every
script as a clickable row: **number + name + one-line description +
Run button**. Clicking a row runs that script directly through
`POST /api/run`, with a confirmation popup for mutating scripts
showing the exact name and description. That path uses only the list
and run endpoints — it does not depend on the router, the embeddings,
or any model, so it keeps working even if the ask box, the router, or
the LLM is down or returns nothing. The ask box is a convenience on
top; the list is the fallback that always works.

- **Numbered list.** Every row shows its number. The ask box accepts
  a number: typing `3` runs script 3 (with the confirmation popup if
  it is mutating). Typing `all` runs every script in list order, one
  at a time, logging each — and because running everything is a big
  mutating action, `all` first shows one confirmation that lists
  exactly what will run, and only proceeds on an explicit Yes. That
  confirmation covers the whole batch (no per-script popups follow),
  and the batch **stops on the first error** — a failed script means
  the rest do not run. Voice input of a number is a later phase; the
  typed number is enough for now.
- **Live filter.** Typing in the ask box live-filters the visible
  list by the same fuzzy scoring as the router, ranked by fuzzy x
  recents. Enter runs the top match when its fuzzy score is good
  enough (0.6), only after confirmation if it is mutating; otherwise
  Enter asks the server router. So most typed requests match by
  fuzzy alone, zero model cost.
- **Keyboard.** Number keys 1–9 run that row, Up/Down move the
  selection, Enter runs the selected row. (Digits typed in the ask
  box itself go to the ask box — type the number there and press
  Enter instead.) Row numbers are stable scan-order numbers, so
  pins never renumber anything.
- **Run tracking.** Each row shows its last result — a check or cross,
  the exit code, and a short output snippet (`✓ 0 · hello from
  hello.ps1`) — until the next action. The status/output area still
  shows the full output of the latest run.
- **Confirmation as a typed plan.** A mutating run — from a row
  click or from the router — shows a dialog with the typed plan:
  name, why it was picked, whether it changes things, and
  "Arguments: none". It has a **View** option that shows the script
  read-only, with Run / Close. LLM text is only ever the "why"
  line — it never becomes a command line.
- **Stars.** Each row has a star: click it to pin the script to the
  top of the list (POST /api/pin, token required). Unpin to restore
  scan order.
- **Clarification path.** When `/api/ask` cannot match a request, the
  widget points at the numbered list, so the user can just type a
  number instead of rewording.
- **Offline cache.** The widget keeps the last-known list in
  `widget-scripts-cache.json` next to it (script metadata only, never
  the token). If the server is briefly unreachable at startup, the
  cached list still shows, marked stale with a "server offline" note,
  and refreshes as soon as the server answers. At startup the widget
  retries the server for about 30 seconds; if it never answers it
  shows "server not running — start KeepTheScriptFlow" instead of
  crashing.
- **Token.** A masked entry on first use, kept in memory only for the
  session, sent only as an `Authorization: Bearer` header, never in a
  URL, never logged, never written to a file. A Forget token button
  clears it. A 401 clears it and re-prompts once.
**Status/output.** A scrollable output area (capped at 200 lines)
  shows each run's output, and each row keeps its last-run result
  (see above).

## Auth — bearer token on run only

Same guard as KeepTheTunnelFlow. The page binds `0.0.0.0` (phone on
home Wi-Fi), so `POST /api/run` requires a bearer token; the GETs
stay public (read-only). Token comes from the
`KEEPTHESCRIPTFLOW_TOKEN` env var — never from `config.json`, never
in code, never logged, never shown in the UI.

The page asks for the token with an inline masked password field on
the first Run (never `window.prompt()`), keeps it in `sessionStorage`
(dies with the tab) plus an in-memory mirror, sends it only as an
`Authorization: Bearer` header, clears it and re-prompts once on a
401, and has a "Forget run token" button. Never `localStorage`, never
baked into the page, never in a URL.

**Fail closed:** if the env var is unset, the server refuses to
start (exit 78) instead of running unauthenticated. There is no
unauthenticated fallback.

## Token setup (on the laptop, before deploying)

### Step 1 — generate once, save in the password manager

On the laptop:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Save that value in the password manager first, before it goes into
any file. This token is different from the KeepTheTunnelFlow token —
one token per program, so rotating one never affects the other.

### Step 2 — the token file

The token lives in its own small file **outside the project folder**,
in the user-profile folder (never in Documents, Desktop, or any
cloud-sync folder). The file contains one line only:

```powershell
# File: $env:USERPROFILE\KeepTheScriptFlow-Token.ps1
$env:KEEPTHESCRIPTFLOW_TOKEN = "<YOUR_TOKEN_HERE>"
```

`<YOUR_TOKEN_HERE>` is a placeholder — replace it with the real token
from the password manager. Never share, copy, or commit this file.

Lock it down with the user-only ACL (same as KeepTheTunnelFlow —
no elevation needed anywhere):

```powershell
$tokenFile = "$env:USERPROFILE\KeepTheScriptFlow-Token.ps1"
icacls "$tokenFile" /inheritance:r
icacls "$tokenFile" /grant:r "$env:USERNAME:(R)"
icacls "$tokenFile"
```

Verify with the final bare `icacls`: the listing should show only the
user `(R)`, with **no `(I)` inherited markers**.

The launcher dot-sources this file at the start and contains no secret
itself. If the token is ever suspected leaked, rotate it: generate a
new one → password manager → update the token file → restart the
server → re-enter it in the browser.

## Start / stop

```powershell
# Start (from the project folder, or double-click the .ps1):
.\start-keep-the-script-flow.ps1
# Scheduled-task / watchdog form (no prompts):
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\Users\YOURNAME\Documents\Codex\keep-the-script-flow\start-keep-the-script-flow.ps1 -NoPrompt

# Stop:
.\stop-keep-the-script-flow.ps1
```

## Verify (after starting on the laptop)

Dot-source the token file first so the shell history holds the
variable name, never the value:

```powershell
. "$env:USERPROFILE\KeepTheScriptFlow-Token.ps1"

curl.exe -s -o NUL -w "GET / -> %{http_code}`n" http://127.0.0.1:8422/
curl.exe -s -o NUL -w "GET /api/scripts -> %{http_code}`n" http://127.0.0.1:8422/api/scripts
curl.exe -s -o NUL -w "POST no token -> %{http_code}`n" -X POST -H "Content-Type: application/json" -d '{"name":"Codex/Check-LaptopHealth.ps1"}' http://127.0.0.1:8422/api/run
curl.exe -s -o NUL -w "POST wrong token -> %{http_code}`n" -X POST -H "Authorization: Bearer WRONG" -H "Content-Type: application/json" -d '{"name":"Codex/Check-LaptopHealth.ps1"}' http://127.0.0.1:8422/api/run
curl.exe -s -w "`nPOST right token -> %{http_code}`n" -X POST -H "Authorization: Bearer $env:KEEPTHESCRIPTFLOW_TOKEN" -H "Content-Type: application/json" -d '{"name":"Codex/Check-LaptopHealth.ps1"}' http://127.0.0.1:8422/api/run
```

Expected, in order: `200`, `200`, `401`, `401`, `200` — the last one
runs `Check-LaptopHealth.ps1`, which is read-only and harmless, and
returns its output with exit code 0. Never type the literal token
into a curl header.

Also open the page from the laptop browser and then the phone on
Wi-Fi: the script list shows, View shows a script read-only, and a
Run prompts for the token once, then shows the output.

Router checks (same token file dot-sourced):

```powershell
# Keyword match, read-only script -> runs immediately, method keyword:
curl.exe -s -X POST -H "Authorization: Bearer $env:KEEPTHESCRIPTFLOW_TOKEN" -H "Content-Type: application/json" -d '{"text":"run check laptop health"}' http://127.0.0.1:8422/api/ask
# No match -> clarification, matched false:
curl.exe -s -X POST -H "Authorization: Bearer $env:KEEPTHESCRIPTFLOW_TOKEN" -H "Content-Type: application/json" -d '{"text":"make me a sandwich"}' http://127.0.0.1:8422/api/ask
# Mutating script -> pending + run_id; confirm it with the returned run_id:
curl.exe -s -X POST -H "Authorization: Bearer $env:KEEPTHESCRIPTFLOW_TOKEN" -H "Content-Type: application/json" -d '{"run_id":"<RUN_ID>","yes":true}' http://127.0.0.1:8422/api/confirm
# Run log has the entries:
Get-Content logs\runs.jsonl -Tail 5
```

Widget checks: double-click `start-widget.ps1` — the numbered list
shows; click a row (read-only runs at once, mutating asks first);
type a script number in the ask box and press Enter; type `all` and
check the confirmation lists every script before you say Yes;
Ctrl+Alt+K hides and shows it again.

## LAN only

**Never port-forward 8422; LAN only.** The token is only exposed to
whoever is on the home Wi-Fi. Nothing outside the home can reach the
page. No TLS in this deployment — deliberate, same reasoning as
KeepTheTunnelFlow: plain HTTP on the LAN is acceptable because the
token's blast radius is bounded (it can only run scripts the account
already has, from the configured folders only). Revisit only if the
threat model changes.

## Deploy

Deploy is a separate step, after the Dec 8 deadlines. Exact laptop
folder: `C:\Users\YOURNAME\Documents\Codex\keep-the-script-flow\`.

1. **Copy the files.** Ship exactly these 8 files (same allowlist
   idea as KeepTheTunnelFlow — no wildcards):
   `server.py`, `config.json`, `index.html`, `widget.pyw`,
   `start-widget.ps1`, `start-keep-the-script-flow.ps1`,
   `stop-keep-the-script-flow.ps1`, `README.md`.
   `scripts.json` and `scripts-embeddings.json` are **generated on the
   laptop, not copied** — they describe the laptop's own scan folders.
   `recents.json` is created at runtime on the laptop (never copied).
   Exclude `test/`, `__pycache__/`, `keep-the-script-flow.log`
   (runtime log), `logs/` (created at runtime),
   `widget-position.json` and `widget-scripts-cache.json` (created by
   the widget on first run). The token file
   (`$env:USERPROFILE\KeepTheScriptFlow-Token.ps1`) is never part of
   the copy — it is created on the laptop in the token step.
2. **Token.** Step 1–2 above, on the laptop: generate, password
   manager, token file, user-only ACL. Verify with bare `icacls`.
3. **Generate the allowlist + embeddings (on the laptop, no token
   needed).** From the project folder, with the server stopped:

   ```powershell
   python server.py --generate-allowlist
   python server.py --generate-embeddings
   ```

   The second command calls Ollama `POST /api/embed` with
   nomic-embed-text — Ollama must be up (confirmed live on
   `127.0.0.1:11434`). Check the output: both files report the script
   count, and `scripts.json` shows the risk per script
   (`read-only` only where `# ktsf: read-only` is declared).
   If a script should be read-only, add the marker to its header
   comment and regenerate.
4. **Manual start.** From a terminal (not the scheduled task first,
   so an exit-78 failure is visible): run the `.ps1` launcher.
   Pass: the listening line prints, the server stays running.
5. **Verify.** The curl sequence above, in order: 200 / 200 /
   401 / 401 / 200 with the health-check output; then the router
   checks (`/api/ask` keyword, clarification, confirm) and the run
   log.
6. **Widget.** Double-click `start-widget.ps1`; verify the numbered
   list, a row run, a number typed in the ask box, and Ctrl+Alt+K.
   First-run debugging: `pythonw widget.pyw` from a terminal in the
   folder, so a startup error is visible.
7. **Page.** Laptop browser, then phone on Wi-Fi: list renders, View
   works, Run prompts once and shows output.
8. **Scheduled task (later step, its own session).** Mirror the
   KeepTheTunnelFlow task: name `KeepTheScriptFlow`, triggers
   AtStartup with delay PT90S plus AtLogOn, LogonType Password,
   ExecutionTimeLimit `PT0S`, MultipleInstances `IgnoreNew`, action
   = the `.ps1` launcher with `-NoPrompt`. Verify the task-started
   server answers, and that stopping the task actually quiets port
   8422 within 10 s (if the server survives the stop, use
   `stop-keep-the-script-flow.ps1`).

Rollback: stop the server/task and delete the laptop folder — nothing
else on the laptop depends on it yet.

## VM test

Tested on the VM Dec 8, 2026 (`test/vm-test.py`, run it with
`python3 test/vm-test.py` from this folder). The test starts the
server against `test/fake-scripts` with shim runners
(`test/bin/powershell`, `test/bin/cmd` — small Python stand-ins for
the Windows runners, test-only) and checks: GET / 200, GET
/api/scripts lists the fake scripts, GET /api/script returns content
and rejects a `../` id with 404, POST /api/run without a token 401,
with a wrong token 401, with the right token runs a harmless fake
script and returns its output and exit code (including a failing
script's exit code 3 and stderr), and starting without the token
exits 78 — plus the router: allowlist/embeddings generation,
risk/aliases/examples on `/api/scripts`, `/api/ask` keyword match
(read-only runs immediately), `/api/ask` fuzzy match (a typo, and an
acronym), `/api/ask` embedding match with the typed plan in the
reply, `/api/confirm` yes runs / no cancels / expired → 410,
`/api/ask` no match → clarification, `/api/ask` auth 401s,
`GET /api/recents` counts completed runs, `POST /api/pin` auth +
unknown-id + pin/unpin, `logs/runs.jsonl` records auto/yes/no/expired
with no token in it, and `widget.pyw` compiles.
**42/42 checks pass.**

The widget's list path is covered by `test/widget-list-check.py`
(run under a virtual display: `xvfb-run -a python3
test/widget-list-check.py`): the window opens, 4 scripts load from
the server, 4 numbered rows render, the cache and position files are
written, `1` runs script 1 (typed-plan dialog, accepted), `9` is
out of range, `2` runs script 2, typing `helo` live-filters to one
row and Enter runs it (row shows `✓ 0 · hello from hello.ps1`),
arrow Down + Enter runs the selected row, starring pins a script to
the top and unstarring restores scan order, the plan dialog's View
shows the script content and Cancel closes it, `all` stops after
the first failing script with the rest idle, and a clarification
points at the numbered list. **PASS.**

Not testable on this VM (no Ollama here, no real display): the
**real** Ollama embedding path (nomic-embed-text) and the LLM
tie-breaker call — the test uses the deterministic `stub` embed
provider and no Ollama, so those two code paths are covered only up
to the point where they call the provider. They are first verified on
the laptop, where Ollama answers on `127.0.0.1:11434`: run
`--generate-embeddings` (exercises the real embed call) and an
`/api/ask` with a low-margin request (exercises the LLM call), and
confirm the response method is `embedding` / `llm`. The Tk window
itself was exercised under Xvfb on the VM; the real Windows rendering,
Ctrl+Alt+K hotkey, and drag are verified on the laptop.

## Copyright

Copyright © 2026 Josue Ivan Sanchez. All rights reserved.
