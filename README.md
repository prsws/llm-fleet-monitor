# LLM Fleet Monitor

A small, dependency-free tool that answers one question at a glance: **which of my local AI inference hosts are running what, right now?**

Give it a list of hosts and it reports, per host:

- **Ollama** — version, currently-loaded models with their keep-alive countdown and GPU-vs-CPU residency (it flags models that have *spilled* to CPU), and the downloaded-model inventory.
- **Whisper / Piper** (Wyoming protocol speech services) — program, version, and a summary of available models / voices and languages.
- **llama-swap** — which model fills each slot (selector), models loading or unloading right now, tokens per second and last use per loaded model, requests per hour over the last 24 hours, requests in flight, and the machine's memory.
- **rapid-mlx** — models, requests and tokens since it started, queue, prompt cache and memory.
- **OpenAI-compatible runners** (e.g. llama.cpp with `/v1/models` endpoint) — server and available models only; this API doesn't say what is loaded. For Ollama use the native `ollama` kind.
- **Reachability** — up or unreachable, with a classified reason: timeout, refused, no-route (the machine is probably off), dns, protocol, auth.

It ships as two pieces:

1. **`llm-fleet-monitor.py`** — the probe. A command-line tool that sweeps the fleet and prints a readable report (or JSON).
2. **`gui.py`** — an optional tiny web dashboard that polls the probe and renders live host cards in the browser. You add, change and remove its hosts on its own **Hosts** page.

Both are **pure Python standard library** — no `pip install`, no frameworks.

---

## Requirements

- Python **3.8 or newer**.
- That's it. No third-party packages.

The web dashboard needs no internet access either: [Pico.css](https://picocss.com/) and [htmx](https://htmx.org/) are vendored in this repo.

---

## Quick start

```bash
git clone https://github.com/prsws/llm-fleet-monitor.git
cd llm-fleet-monitor

# Live web dashboard: open http://127.0.0.1:8766 and add your hosts under "Manage hosts"
python3 gui.py

# One-shot report in the terminal, for the same hosts
python3 llm-fleet-monitor.py llm-fleet.db
```

---

## The host list

**One entry = one endpoint = one service.** There are two ways to keep the list:

- **The dashboard's own list.** It is a SQLite file, `llm-fleet.db`, created empty next to `gui.py` on the first start. Edit it on the dashboard's Hosts page (`/hosts`); a change is checked at once. The same endpoint can't be listed twice with the same kind.
- **A CSV file**, for using the command-line probe without the dashboard.

The probe reads either one. The dashboard reads only its own list: it does not read, import or export CSV files.

Both have the same fields. As a CSV, with a header row:

```csv
sort,hostname,description,endpoint,kind
10,studio,"llama-swap in front of several models",192.0.2.10:7999,llama-swap
20,gpu-box,"Main Ollama box",192.0.2.20:11434,ollama
30,mini,"rapid-mlx",192.0.2.30:8000,rapid-mlx
40,mini,"Speech to text",192.0.2.30:10300,whisper
50,mini,"Text to speech",192.0.2.30:10200,piper
60,llamabox,"llama.cpp endpoint",192.0.2.40:8080,openai
```

| Column        | Meaning                                                                 |
|---------------|-------------------------------------------------------------------------|
| `sort`        | Integer display/order key. Required, must not be empty. Rows are ordered by `sort`; ties are broken by `endpoint`. |
| `hostname`    | A free-text label for the row. Not used for ordering or uniqueness — see `sort` and `endpoint`. The dashboard puts rows with the same address on one card, titled with the first row's hostname. |
| `description` | A short sentence describing the check. Quote it if it contains commas.  |
| `endpoint`    | `host:port` for this one service, without `http://`. Host may be an IP or DNS name; the port is required (1 to 65535). |
| `kind`        | What answers there: `llama-swap`, `ollama`, `openai` (any OpenAI-compatible server, e.g. llama.cpp), `rapid-mlx`, `whisper` or `piper` (Wyoming speech services). Case, hyphens and underscores don't matter. |

Rules (the Hosts page refuses such entries instead of skipping them):

- `sort` is required and must be an integer. Rows with a missing or non-integer `sort` are skipped with a warning.
- Rows with a missing or unknown `kind`, or a bad `endpoint`, are skipped with a warning.
- **Older CSV lists still work.** Before schema version 5 the kind was one true/false column per provider (`ollama,whisper,piper,openai` and optionally `rapidmlx`), with exactly one `true` per row. There is no such column for llama-swap: to monitor it, switch the list to `kind`. A list can have both; a filled-in `kind` wins.

> **Heads up — don't commit your real host list.** A populated `llm-fleet.csv` or `llm-fleet.db` is a map of your internal network (IPs, hostnames, which boxes run inference). Keep it out of version control. Ship/commit only a sanitized `example.llm-fleet.csv` with dummy values, and keep both files in your `.gitignore` (they are in this repo's).

---

## Usage — the probe (CLI)

```
python3 llm-fleet-monitor.py HOSTS [--timeout SECONDS] [--json] [--verbose] [--fail-on-unreachable]
```

| Flag                     | Effect                                                                                  |
|--------------------------|-------------------------------------------------------------------------------------------|
| `HOSTS`                  | Path to the host list: a CSV, or the dashboard's `llm-fleet.db` (required).              |
| `--timeout SECONDS`      | Per-endpoint connect+read timeout. Default `3.0`.                                        |
| `--json`                 | Emit the JSON envelope (`schema_version: 5`) to stdout instead of text. Ignores `--verbose`. |
| `--verbose`              | Text mode only: expand the full model and voice lists instead of a count. |
| `--fail-on-unreachable`  | Exit with code `1` if any endpoint was unreachable (useful for cron / monitoring).      |
| `--version`              | Print the version and exit.                                                              |

The probe runs all endpoints **concurrently**, with a per-endpoint timeout, and one dead host never aborts the sweep — unreachable hosts are reported, not fatal.

**Exit codes:**

| Code | Meaning                                                              |
|------|---------------------------------------------------------------------|
| `0`  | Ran and produced a report. (This is the default even if some hosts are down — reporting a down host is success.) |
| `1`  | Only with `--fail-on-unreachable`: at least one endpoint was unreachable. |
| `2`  | The tool itself couldn't run — host list missing/unreadable, etc.         |

### Example output (text)

```
gpu-box — Main Ollama box
  endpoint   192.168.1.20:11434  [ollama]
  reachable  yes (11 ms)
  version    0.30.6
  loaded (ps):
    gpt-oss:20b      14.1 GB  vram  5.6 GB (39% GPU — SPILLED)  ttl 4m12s
  downloaded (ls): 3 models
    gpt-oss:20b (20.9B MXFP4), llama3.1:8b (8.0B Q4_K_M), qwen2.5:7b (7.6B Q4_K_M)

voice-stt — Whisper speech-to-text
  endpoint   192.168.1.30:10300  [whisper/wyoming]
  reachable  yes (5 ms)
  program    mlx-whisper 1.4.0
  models     whisper-large-v3-turbo [99 langs]
```

`SPILLED` marks a loaded model whose weights don't fully fit in VRAM and have partly fallen back to system RAM — the GPU-vs-CPU split is the signal this tool exists to surface.

### JSON output

`--json` prints a single envelope: `{ "schema_version": 5, "probed_at": "...", "results": [ ... ], "warnings": [ ... ] }`. This is the stable, machine-readable contract — point dashboards or monitoring at it. The schema is versioned; changes are listed here.

Every record carries all six provider keys (`ollama`, `whisper`, `piper`, `openai`, `rapidmlx`, `llamaswap`). The one matching `provider` is filled in when the host is reachable; the rest are `null`.

**Schema version 5** (current):

- Adds the `llamaswap` block: `version`, `slots`, `models`, `in_flight`, `memory`, `activity`. `models` leaves out aliases and models on peers, and includes unlisted models only while they are loaded. If `activity.truncated` is true there were more requests than the probe reads: the oldest `hours` then have `null` counts, and the first counted hour may be incomplete.
- Adds the top-level `warnings` list (skipped host-list rows) and the `no-route` error kind.
- `rapidmlx`: a model listed under two names is now one entry with `aliases`; adds `context_length` and `is_embedding`; `health` is now one word, `healthy` or what keeps the server from being ready (such as `loading`); `residency` is gone (it was a fixed text, not a reading).

Version 4 added the `rapidmlx` block. Version 3 added `openai` and the `auth` error kind.

---

## Usage — the web dashboard (optional)

```
python3 gui.py [--fixture] [--db PATH] [--port N] [--host ADDR] [--title TEXT]
```

| Flag           | Effect                                                                          |
|----------------|-----------------------------------------------------------------------------------|
| `--fixture`    | Serve a captured `sample.json` instead of probing live hosts (handy for trying the UI, or development with no hosts up). |
| `--db PATH`    | Use a specific host list. Default: `llm-fleet.db` next to the script. Created empty if missing. |
| `--port N`     | Port to bind. Default `8766`.                                                    |
| `--host ADDR`  | Address to bind. Default `127.0.0.1` (this machine only). `0.0.0.0` opens it to your whole network, **without a login**. |
| `--title TEXT` | Page title and heading. Default `LLM Fleet Monitor`.                             |
| `--version`    | Print the version and exit.                                                      |

It serves these routes:

| Route              | Returns                                                       |
|--------------------|--------------------------------------------------------------|
| `GET /`            | The full page — host cards that auto-refresh.                |
| `GET /fragment/hosts` | Just the cards fragment (what the page polls every 10 s). Answers `304` when the page already shows it. |
| `GET /fragment/checked` | The "Checked 16:30:05" line. |
| `GET /status.json` | The raw JSON envelope (the same machine-readable contract as the probe's `--json`). |
| `GET /hosts` | The host list and its form; `?edit=ID` opens one entry. |
| `POST /hosts/save`, `POST /hosts/delete` | What that form sends. Refused if it comes from another website. |

How it works: a background thread re-runs the probe every 10 seconds and caches the result in memory; the dashboard only ever reads that cache, so a slow or dead host can't hang the page. The browser polls the fragment via HTMX and only repaints when the data actually changes. Only the host list is stored, never results: the 24-hour request history is llama-swap's own.

Problems with the host list show on the page too: skipped rows are listed, and if a check fails altogether the page keeps the last good results and says it is not updating. A server error doesn't clear an open page either: the cards stay, and the "Checked" line says they are not updating.

---

## How probing works

- **Ollama** is queried over its HTTP API (`/api/version`, `/api/ps`, `/api/tags`) — no SSH, no agent on the host.
- **Whisper / Piper** are queried over the **Wyoming protocol** (TCP) using its `describe`→`info` handshake — the tool asks the service to describe itself and reads back program, version, and available models/voices. No audio is sent.
- **OpenAI-compatible runners** are queried over HTTP at `GET /v1/models` — read-only inventory check. No API key support; endpoints that require authentication report an `auth` error.
- **rapid-mlx** adds `/health` and `/v1/status`.
- **llama-swap** (checked against v266) is queried at `/v1/models`, `/api/events` (only the opening snapshot; `/running` if that fails), `/api/version`, `/metrics` and `/api/metrics/activity`. The history is re-read only after a new request, because llama-swap's database is shared with live traffic. Prompts, request headers, client addresses and model start commands are never kept.

Everything is read-only network probing. The tool never writes to or changes the hosts it monitors. **A GET is not automatically harmless:** llama-swap's `GET /unload` unloads models, and anything under `/upstream/` can start one. The probe therefore refuses any path that is not on its short list (`ALLOWED_PATHS`), also when a server redirects to it.

To add a provider, add a `kind` and a probe — the one-service-per-row shape stays the same.

---

## Notes & known rough edges

- **htmx and Pico.css are vendored, not loaded from a CDN**, so the page works offline and never changes under you. `htmax.js` and `hx-ptag.js` are the unmodified files from htmx 4.0.2 (`dist/htmax.js`, `dist/ext/hx-ptag.js`); `pico.min.css` is Pico 2.1.1. To update, replace the files — don't edit them. `hx-ptag.js` is what lets the server answer "nothing changed"; `htmax.js` does not include it.
- The dashboard is intentionally tiny and localhost-only by default. `--host 0.0.0.0` opens it to your network; it ships with no login, so **anyone who can open the page can also change the host list**. The only guard is that other websites can't submit the form through your browser.
- **Upgrading to 2.1:** `gui.py --csv` is gone. The dashboard starts with an empty list, so enter your hosts once on the Hosts page. An existing systemd service will not start until its unit gives it a place to write: see INSTALLATION.md, section 14.

---

## Third-party components

- **HTMX** 4.0.2 (`htmax.js` and `hx-ptag.js`, vendored in this repo) — © Big Sky Software, licensed **[0BSD](https://opensource.org/license/0bsd) (Zero-Clause BSD)**. 0BSD is public-domain-equivalent and requires no attribution; this note is provenance, not obligation. Upstream: [htmx.org](https://htmx.org/).
- **Pico.css** 2.1.1 (`pico.min.css`, vendored in this repo) — licensed **MIT**. Upstream: [picocss.com](https://picocss.com/).

## License

MIT — see [LICENSE.md](LICENSE.md). Copyright (c) 2026 José F. Reyes-Santana.