# AGENTS: Guide for AI coding agents

Purpose
- Short, actionable orientation for an agent to become productive in this repo.
- The CODE is the source of truth. Where this file and the code disagree, the
  code wins — verify against it before acting.

Big picture
- A small probe + dashboard for monitoring local LLM inference services.
- Two components, pure Python standard library, NO build step, no pip installs:
  - Probe CLI: `llm-fleet-monitor.py` — reads a list of hosts (a CSV, or the
    GUI's database), probes providers
    concurrently (Ollama over HTTP; Whisper/Piper over the Wyoming TCP
    protocol; llama-swap, rapid-mlx and other OpenAI-compatible runners over
    HTTP), normalizes results into a versioned JSON envelope, renders
    text or JSON.
  - Web GUI: `gui.py` — stdlib `ThreadingHTTPServer`. A background thread
    re-runs the probe every REFRESH_SECONDS and caches the envelope; HTTP
    handlers only read the cache. The host list is SQLite, edited at `/hosts`. Renders server-side HTML fragments swapped
    by vendored HTMX.

Hard fences — read before editing anything
- `gui.py` contains a block commented "COMMENTED OUT ON PURPOSE BY JOSE ...
  DO NOT MODIFY". Leave it byte-identical.
- `htmax.js`, `hx-ptag.js` (htmx 4.0.2, 0BSD) and `pico.min.css` (Pico 2.1.1,
  MIT) are NOT project code. They are unmodified upstream files, served locally
  on purpose. Never edit or reformat them; to update, replace the whole file.
- HTTP requests go through `_open()` in the probe, which refuses any path not in
  `ALLOWED_PATHS`, redirects included. A GET is not automatically safe: llama-swap's `GET /unload`
  unloads models and `/upstream/...` can start one; rapid-mlx has mutating
  routes too. Before adding a path, check in the server's source that it only
  reads.
- Never keep llama-swap's request headers, client addresses, captures or start
  commands. `/status.json` has no login.
- UI copy and layout choices that look unusual are deliberate José edits:
  provider icons (no `[provider]` text tags in the GUI), the status wording
  with arrows, "Running models (ps)" labels, the emoji in the model tables, the
  blinking SPILLED, the two-line card header. Do not revert or normalize them.
- The ptag hash in `envelope_ptag()` deliberately EXCLUDES latency and
  expires_at and buckets ttl_seconds to the minute, so the DOM only repaints
  on real change. Do not "fix" it by adding volatile fields back. That is also
  why the cards show no latency (it is in `/status.json` and the CLI), and why
  the "Checked" line is polled on its own.
- The host list (`llm-fleet.db`) is the only thing stored on disk. History shown on the page is llama-swap's own.

Key files and entrypoints
- `llm-fleet-monitor.py`
  - `make_row(entry)` — the only validation of a host-list entry; CSV, database
    and the GUI's form all go through it.
  - `read_rows(path)` — reads a CSV or, told by its header, the GUI's
    database (read-only). Required CSV columns:
    `sort,hostname,description,endpoint,kind`. `kind` is one of `KINDS`.
    Lists from before schema v5, with one true/false column per provider, must
    keep working (`_FLAG_COLUMNS`); don't add new flag columns. `sort` must be
    an integer; invalid rows warn and skip; missing columns are a startup error
    (exit 2).
  - `build_record(row)` — maps provider → probe function. New providers plug
    in here plus a `probe_{provider}` helper returning the same tuple shape.
  - `probe_ollama` — GET `/api/version`, then `/api/ps` and `/api/tags`.
  - `probe_wyoming` — TCP `describe`→`info` handshake (see
    `wyoming_describe`, `extract_whisper_info`, `extract_piper_info`).
  - `probe_llamaswap` — `/v1/models` decides reachability; everything else is
    optional and degrades to null. Its activity database has one connection that
    live requests share, so history is re-read only when a new request arrived
    (`previous`). Keep it that way.
  - `probe_rapidmlx` — `/v1/models`, `/health`, `/v1/status`.
  - `run_probe(rows, ...)` — ThreadPoolExecutor sweep; emits the envelope.
    `schema_version` is set here — read the current value from the code, and
    if you change the envelope shape, bump it and update docs + tests.
  - `probe_fleet(hosts_path, ...)` — import-safe one-call entrypoint (the GUI
    uses it). Keep it side-effect free.
  - CLI: `python3 llm-fleet-monitor.py HOSTS [--timeout N] [--json]
    [--verbose] [--fail-on-unreachable]` — the list (CSV or database) is
    POSITIONAL (only gui.py has a `--db` flag; do not confuse the two).
  - `__version__` is the app's version; `VERSION` in `gui.py` must match (tested).
  - Exit codes are a REPORTER model: 0 = ran and reported, even if hosts are
    down (a down host is a finding, not a failure); 1 only with
    `--fail-on-unreachable`; 2 = the tool itself couldn't run. Preserve this.

- `gui.py`
  - `python3 gui.py [--db PATH] [--host ADDR] [--port N] [--title TEXT]
    [--fixture]` — binds 127.0.0.1:8766 by default. `--fixture` serves `sample.json` instead of
    probing (use it to exercise the server with no live hosts).
  - Host list: one `hosts` table (`open_hosts`, `list_hosts`, `save_host`,
    `delete_host`), created empty if missing. No CSV import or export in 2.1, on
    purpose. Every change sets `_list_changed`, which wakes the probe thread.
  - `/hosts` uses plain HTML forms, no htmx, so no refresh can wipe what is being
    typed. There is no login; `_from_this_site()` refuses forms sent by other
    websites. Keep that check on every POST.
  - Routes: `/` (page), `/hosts`, `POST /hosts/save` and `/hosts/delete`, `/fragment/hosts` (polled cards fragment, 304 when
    unchanged), `/fragment/checked`, `/status.json` (raw envelope), static:
    `STATIC_FILES` and `/images/*`.
  - Rendering: server-side HTML strings; every dynamic value goes through
    `html_escape()`. One card per machine (rows sharing an address), one
    `_*_body` function per provider. Accordions carry stable ids (`ld-`, `dl-`,
    `oa-`, `rm-`, `ls-`, `hr-` + slug) — load-bearing, keep them. They stay open
    across swaps because `open` is in htmx's `morphIgnore` (set in the page
    head). Don't use `hx-preserve` for this: it freezes the content as well.
  - `render_cards()` returns the page tag with the HTML. The tag covers the
    envelope, warnings, sweep errors and every relative time shown (`Clock`).
    `hx-ptag.js` sends it back, and the server answers 304 if it still matches.
    Error answers carry no tag, so `noSwap` in the page's htmx config keeps them
    from replacing the cards; otherwise the next 304 would leave them there.
  - `import_probe_module(path)` loads the probe by file path (the filename
    has hyphens, so normal `import` cannot work — importlib only).

Developer workflow
- Run everything from the REPO ROOT.
- Tests: `python3 -m unittest` (discovery finds `tests/test_*.py`; expect a
  nonzero test count in the output — if it says "Ran 0 tests" something is
  wrong, do not treat it as green).
- Tests load the modules by path (`load_monitor_module` / `load_gui_module`):
  keep both files import-safe — no top-level side effects, no network at
  import time, all CLI behavior under `if __name__ == "__main__":`.
- After changing probe or rendering behavior: run the tests, then start
  `python3 gui.py --fixture` and eyeball `/` and `/status.json`.
- Paths in code resolve relative to the script file
  (`Path(__file__).resolve().parent`), never the working directory. Follow
  that pattern for any new file access.

Conventions
- Absent data is `null`, never `""`, throughout the envelope; renderers omit
  rows/lines for null fields rather than printing placeholders.
- Human-readable sizes/TTLs via the existing `human_size` / `human_ttl`
  helpers (note: the CLI and GUI ttl formats intentionally differ slightly).
- Pico.css variables in `style.css`; the only fixed colors are the few declared
  at its top. Check light and dark.
- Docs live in `README.md` (public contract: host list format, flags, exit codes,
  JSON schema) and `INSTALLATION.md` (Debian deployment: bare metal, VM or LXC). If your change alters
  behavior they describe, update them in the same change — doc drift is the
  most common defect in this repo's history.

References
- Host-list rules and flags: `llm-fleet-monitor.py` (make_row, read_rows, main), `README.md`
- Provider probes: `llm-fleet-monitor.py` (`probe_*`)
- GUI swap/ptag behavior: `gui.py` (envelope_ptag, render_cards)
- Tests: `tests/test_llm_fleet_monitor.py`, `tests/test_gui.py`