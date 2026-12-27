#!/usr/bin/env python3
"""
Tiny stdlib-only GUI for llm-fleet-monitor.

Hard rules obeyed:
- All paths resolved relative to this file (no cwd use).
- Probe imported by absolute path via importlib (filename has a dash).
- Background thread performs probing on a fixed cadence; handlers only read cache.
- Do one probe at startup so the first page has data.
- HTTP implemented with http.server.ThreadingHTTPServer + BaseHTTPRequestHandler.

Routes:
  GET /                  Full HTML page (Pico.css + HTMX 4 + initial cards)
  GET /fragment/hosts    Cards fragment only (for HTMX polling); 304 if unchanged
  GET /fragment/checked  "Checked 16:30:05" line, polled separately
  GET /status.json       Cached envelope as JSON
  GET /hosts             The host list, with a form to add or (?edit=ID) change one
  POST /hosts/save       Add or change a host, then back to /hosts
  POST /hosts/delete     Remove a host, then back to /hosts

Flags:
  --fixture            Serve HERE/sample.json instead of probing (dev fixture)
  --db PATH            Host list database (default HERE/llm-fleet.db; created if missing)
  --port N             Override port (default 8766)
  --host ADDR          Address to bind (default 127.0.0.1; 0.0.0.0 = whole LAN, no login)
  --title TEXT         Page title and heading (default "LLM Fleet Monitor")

Run:
  python gui.py --fixture
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import signal
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit


# ------------------------- Config -------------------------

VERSION = "2.1"         # same as __version__ in the probe

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "llm-fleet.db"
PROBE_PATH = HERE / "llm-fleet-monitor.py"
FIXTURE_JSON = HERE / "sample.json"

HOST = "127.0.0.1"      # default for --host; 0.0.0.0 for external access (unsecure)
DEFAULT_PORT = 8766
DEFAULT_TITLE = "LLM Fleet Monitor"
REFRESH_SECONDS = 10
MAX_FORM_BYTES = 64 * 1024

# Local files the page needs: route -> (file next to this script, content type).
STATIC_FILES = {
    "/htmax.js": ("htmax.js", "application/javascript; charset=utf-8"),
    "/hx-ptag.js": ("hx-ptag.js", "application/javascript; charset=utf-8"),
    "/pico.min.css": ("pico.min.css", "text/css; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


# ------------------------- Probe Import -------------------------

def import_probe_module(path: Path):
    spec = importlib.util.spec_from_file_location("fleet_probe", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load probe module from {path}")
    mod = importlib.util.module_from_spec(spec)
    # Ensure the module is visible in sys.modules during execution so that
    # decorators (e.g., @dataclass) and typing.get_type_hints can resolve
    # the module context correctly. Without this, some Python versions may
    # throw errors like: "'NoneType' object has no attribute '__dict__'".
    sys.modules[spec.name] = mod  # type: ignore[index]
    spec.loader.exec_module(mod)  # type: ignore[assignment]
    return mod


# ------------------------- Host list -------------------------

# Set by main(). HOSTS_DB stays None with --fixture: there is no list to edit then.
HOSTS_DB: Optional[Path] = None
PROBE: Any = None               # the probe module; its make_row() checks every entry

# Wakes the probe thread, so an edited list is checked at once.
_list_changed = threading.Event()

_HOSTS_TABLE = """
CREATE TABLE IF NOT EXISTS hosts (
    id INTEGER PRIMARY KEY,
    sort INTEGER NOT NULL,
    hostname TEXT NOT NULL,
    description TEXT NOT NULL,
    endpoint TEXT NOT NULL COLLATE NOCASE,
    kind TEXT NOT NULL,
    UNIQUE (endpoint, kind)
)"""


def open_hosts(path: Path) -> sqlite3.Connection:
    """Open the list, creating it empty if it isn't there. The caller closes it."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(_HOSTS_TABLE)
    except sqlite3.Error:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def list_hosts(path: Path) -> List[Dict[str, Any]]:
    with closing(open_hosts(path)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM hosts ORDER BY sort, endpoint")]


def save_host(path: Path, host_id: Optional[int], fields: Dict[str, str]) -> None:
    """Add a host, or change the one with this ID. ValueError says what is wrong."""
    row = PROBE.make_row(fields)
    values = (row.sort, row.hostname, row.description, row.endpoint, row.provider)
    try:
        with closing(open_hosts(path)) as conn, conn:
            if host_id is None:
                conn.execute("INSERT INTO hosts (sort, hostname, description, endpoint, kind) VALUES (?, ?, ?, ?, ?)", values)
            elif not conn.execute("UPDATE hosts SET sort = ?, hostname = ?, description = ?, endpoint = ?, kind = ? "
                                  "WHERE id = ?", values + (host_id,)).rowcount:
                raise ValueError("this host is no longer in the list")
    except sqlite3.IntegrityError:
        raise ValueError(f"{row.endpoint} is already in the list as {KIND_NAMES[row.provider]}") from None
    except OverflowError:
        raise ValueError("the sort number is too large") from None
    _list_changed.set()


def delete_host(path: Path, host_id: int) -> None:
    with closing(open_hosts(path)) as conn, conn:
        conn.execute("DELETE FROM hosts WHERE id = ?", (host_id,))
    _list_changed.set()


# ------------------------- Cache -------------------------

_cache_lock = threading.RLock()
_cached_envelope: Dict[str, Any] = {"schema_version": 5, "probed_at": None, "results": []}


# Why the last sweep produced nothing (e.g. the host list can't be read), or None. The cached
# envelope is then the last good one, and the page says so.
_sweep_error: Optional[str] = None


def set_sweep_error(message: Optional[str]) -> None:
    global _sweep_error
    with _cache_lock:
        _sweep_error = message


def get_sweep_error() -> Optional[str]:
    with _cache_lock:
        return _sweep_error


# True while building the cards fails. Open pages then keep their last good
# cards, so the "Checked" line has to say that they are old.
_cards_failing = False


def _iso_to_epoch(ts: Any) -> Optional[float]:
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _rmlx_key(rec: Dict[str, Any]):
    # endpoint alone is not unique: one host:port may appear under two
    # providers (see the ollama/openai pair on the Studio).
    return (rec.get("endpoint"), rec.get("provider"))


def annotate_rapidmlx_deltas(new_env: Dict[str, Any], prev_env: Dict[str, Any]) -> None:
    """Attach `activity.delta` to each rapid-mlx record, in place.

    A rapid-mlx process serves one main model for its whole life: no
    loaded/unloaded transition. `total_requests_processed` is the only latched
    signal a poller can use — monotonic, so a 3 s inference that starts and
    ends between two polls still moves it.

    Restart guard: a counter that moves BACKWARDS, or an uptime that shrinks,
    means the server was restarted. Emit `restarted: true` and a null delta.
    Never emit a negative — a negative here would read as "negative requests"
    on the card and quietly corrupt any rate built on top of it.
    """
    prev: Dict[Any, Dict[str, Any]] = {}
    for rec in prev_env.get("results", []) or []:
        if rec.get("provider") != "rapidmlx":
            continue
        act = ((rec.get("rapidmlx") or {}).get("activity")) or None
        if act:
            prev[_rmlx_key(rec)] = act

    t_new = _iso_to_epoch(new_env.get("probed_at"))
    t_old = _iso_to_epoch(prev_env.get("probed_at"))
    interval = (t_new - t_old) if (t_new and t_old and t_new > t_old) else None

    for rec in new_env.get("results", []) or []:
        if rec.get("provider") != "rapidmlx":
            continue
        act = ((rec.get("rapidmlx") or {}).get("activity")) or None
        if not act:
            continue
        pa = prev.get(_rmlx_key(rec))
        if not pa:
            act["delta"] = None          # first sighting; nothing to diff yet
            continue

        cur_r, prev_r = act.get("total_requests_processed"), pa.get("total_requests_processed")
        cur_u, prev_u = act.get("uptime_s"), pa.get("uptime_s")

        restarted = False
        if isinstance(cur_u, (int, float)) and isinstance(prev_u, (int, float)) and cur_u < prev_u:
            restarted = True
        if isinstance(cur_r, int) and isinstance(prev_r, int) and cur_r < prev_r:
            restarted = True

        if restarted or not (isinstance(cur_r, int) and isinstance(prev_r, int)):
            act["delta"] = {"restarted": restarted, "requests": None,
                            "interval_s": interval, "hit_rate": None}
            continue

        cc, pc = act.get("cache") or {}, pa.get("cache") or {}
        dh = dm = None
        recent_hit_rate = None
        if all(isinstance(x, int) for x in (cc.get("hits"), pc.get("hits"),
                                            cc.get("misses"), pc.get("misses"))):
            dh, dm = cc["hits"] - pc["hits"], cc["misses"] - pc["misses"]
            if dh >= 0 and dm >= 0 and (dh + dm) > 0:
                recent_hit_rate = dh / (dh + dm)

        act["delta"] = {
            "restarted": False,
            "requests": cur_r - prev_r,
            "interval_s": interval,
            "hits": dh,
            "misses": dm,
            "hit_rate": recent_hit_rate,
        }


def set_envelope(env: Dict[str, Any]) -> None:
    with _cache_lock:
        env = json.loads(json.dumps(env))
        annotate_rapidmlx_deltas(env, _cached_envelope)
        # store a deep-ish copy to avoid mutation surprises
        _cached_envelope.clear()
        _cached_envelope.update(env)


def get_envelope() -> Dict[str, Any]:
    with _cache_lock:
        return json.loads(json.dumps(_cached_envelope))


def envelope_ptag(env: Dict[str, Any]) -> str:
    """
    Produce a stable page tag for the current fleet results, suitable for the
    htmx ptag extension to suppress no-op swaps.

    WHY: Raw results include volatile fields that change nearly every poll
    (`latency_ms`, per-model `expires_at`, and `ttl_seconds` ticking down),
    which would defeat change detection. We therefore compute the hash over a
    NORMALIZED deep copy that:
      - removes `latency_ms` from each host result;
      - removes `expires_at` from each loaded-model entry;
      - replaces each loaded-model `ttl_seconds` with a bucketed `ttl_bucket`:
          * the string "forever" stays "forever";
          * numeric becomes int(ttl_seconds)//60 (minutes floor);
          * missing/None stays None.
    All other fields (reachability, errors, versions, loaded model names/sizes,
    GPU fraction, downloaded inventory, whisper/piper blocks) remain as-is in
    the hash input. This yields stable tags within the same TTL minute, and tag
    changes on real state transitions or TTL minute rollovers.
    """
    # Start from a JSON round-trip to deep-copy without mutating the cache
    src_results = json.loads(json.dumps(env.get("results", [])))

    def _ttl_bucket(val: Any):
        if val is None:
            return None
        if val == "forever":
            return "forever"
        try:
            return int(val) // 60
        except Exception:
            return None

    norm_results: List[Dict[str, Any]] = []
    for rec in src_results:
        if not isinstance(rec, dict):
            norm_results.append(rec)
            continue
        r = dict(rec)
        # Remove volatile host-level latency
        r.pop("latency_ms", None)

        # Provider-specific normalization
        prov = r.get("provider")
        if prov == "ollama" and isinstance(r.get("ollama"), dict):
            o = dict(r["ollama"])  # type: ignore[index]
            # Normalize loaded models
            loaded = []
            for m in o.get("loaded") or []:
                if not isinstance(m, dict):
                    loaded.append(m)
                    continue
                mm = dict(m)
                mm.pop("expires_at", None)
                if "ttl_seconds" in mm:
                    mm["ttl_bucket"] = _ttl_bucket(mm.get("ttl_seconds"))
                    mm.pop("ttl_seconds", None)
                else:
                    mm["ttl_bucket"] = _ttl_bucket(None)
                loaded.append(mm)
            o["loaded"] = loaded
            r["ollama"] = o
        elif prov == "rapidmlx" and isinstance(r.get("rapidmlx"), dict):
            # Volatile every poll: uptime ticks, tps floats, interval jitters,
            # metal.active wobbles. Left in, they'd change the tag on every
            # sweep and defeat the no-op-swap suppression this hash exists for.
            rm = json.loads(json.dumps(r["rapidmlx"]))
            act = rm.get("activity")
            if isinstance(act, dict):
                for k in ("uptime_s", "generation_tps", "prompt_tps"):
                    act.pop(k, None)
                metal = act.get("metal")
                if isinstance(metal, dict) and isinstance(metal.get("active_memory_gb"), (int, float)):
                    metal["active_memory_gb"] = round(metal["active_memory_gb"], 1)
                d = act.get("delta")
                if isinstance(d, dict):
                    d.pop("interval_s", None)
            r["rapidmlx"] = rm
        elif prov == "llamaswap" and isinstance(r.get("llamaswap"), dict):
            # Memory use wobbles by megabytes; the page shows whole GB.
            ls = dict(r["llamaswap"])
            mem = ls.get("memory")
            if isinstance(mem, dict):
                ls["memory"] = {k: _whole_gib(v) for k, v in mem.items()}
            r["llamaswap"] = ls
        # whisper/piper blocks are kept as-is

        norm_results.append(r)

    s = json.dumps({"results": norm_results}, sort_keys=True, separators=(",", ":"))
    return sha256(s.encode("utf-8")).hexdigest()


# ------------------------- Humanizers -------------------------

def _whole_gib(n: Any) -> Optional[int]:
    return round(n / 1024 ** 3) if isinstance(n, (int, float)) else None


def human_size(n: Optional[int]) -> str:
    if n is None:
        return "?"
    gb = 1_000_000_000
    mb = 1_000_000
    if n >= gb:
        return f"{n/gb:.1f} GB"
    if n >= mb:
        return f"{n/mb:.1f} MB"
    return f"{n} B"


def human_ttl(ttl_seconds: Any) -> str:
    if ttl_seconds is None:
        return "?"
    # The probe emits the string "forever" for permanently-loaded models
    # (keep_alive = -1); preserve that instead of coercing it to int.
    if ttl_seconds == "forever":
        return "forever"
    try:
        s = int(ttl_seconds)
    except Exception:
        return "?"
    if s < 0:
        return "0s"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m}m"
    if m > 0:
        return f"{m}m{sec}s"
    return f"{sec}s"


# ------------------------- Rendering -------------------------

class Clock:
    """Relative times ("3 h ago"), measured from the sweep, not the wall clock.

    So a page is a pure function of its envelope. Every phrase handed out is
    remembered: they join the page tag, and an otherwise unchanged page is
    repainted exactly when one of its phrases changes.
    """

    def __init__(self, probed_at: Any):
        self.now = _iso_to_epoch(probed_at)
        self.phrases: List[str] = []

    def _say(self, phrase: str) -> str:
        self.phrases.append(phrase)
        return phrase

    def span(self, seconds: Any) -> str:
        if not isinstance(seconds, (int, float)):
            return self._say("?")
        minutes = int(max(0, seconds)) // 60
        if minutes < 1:
            return self._say("under a minute")
        if minutes < 60:
            return self._say(f"{minutes} min")
        hours = minutes // 60
        if hours < 24:
            return self._say(f"{hours} h")
        days, hours = divmod(hours, 24)
        return self._say(f"{days} d {hours} h" if hours else f"{days} d")

    def since(self, iso: Any) -> Optional[str]:
        then = _iso_to_epoch(iso)
        if then is None or self.now is None:
            return None
        return self.span(self.now - then)


ICONS = {
    "ollama": "ollama.png",
    "whisper": "Whisper.png",
    "piper": "Piper.png",
    "openai": "OpenAI.png",
    "rapidmlx": "OpenAI.png",       # it speaks the OpenAI API
}
KIND_NAMES = {
    "ollama": "Ollama",
    "openai": "OpenAI-compatible",
    "rapidmlx": "rapid-mlx",
    "llamaswap": "llama-swap",
    "whisper": "Speech to text",
    "piper": "Text to speech",
}
# llama-swap states of a model that is in memory, or on its way in or out.
ACTIVE_STATES = ("starting", "ready", "stopping")
CACHE_NEARLY_FULL = 0.85


def _slugify(h: str) -> str:
    # Lowercase and replace non-alphanumerics with '-'
    out = []
    for ch in (h or "").lower():
        if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            out.append(ch)
        else:
            out.append("-")
    # Collapse consecutive dashes
    slug = "".join(out)
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-") or "host"


def _slug(rec: Dict[str, Any]) -> str:
    # DOM ids are keyed on (endpoint, provider), never hostname. hostname is a
    # free-text display label with no uniqueness guarantee. endpoint ALONE isn't
    # enough either: Ollama serves its native API and an OpenAI-compatible
    # /v1/models on the SAME port, so two rows can share one host:port.
    return _slugify(f"{rec.get('endpoint', '?')}-{rec.get('provider', '?')}")


def _split_endpoint(rec: Dict[str, Any]) -> Tuple[str, str]:
    host, _sep, port = str(rec.get("endpoint") or "?").rpartition(":")
    return (host or port), (f":{port}" if host else "")


def _plural(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def _model_table(title: str, rows: List[Tuple[str, str]]) -> str:
    """One model as a small table. `title` and row values are escaped here."""
    body = "".join(
        f'<tr><td>{label}</td><td>{html_escape(value)}</td></tr>' for label, value in rows)
    return (f'<table class="model-table"><thead><tr><th colspan="2">{html_escape(title)}</th></tr></thead>'
            f'<tbody>{body}</tbody></table>')


def _facts(rows: List[Tuple[str, str]]) -> str:
    """Label/value list. Values are HTML already escaped by the caller."""
    return '<dl class="facts">' + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"


def _is_merged_shim(rec: Dict[str, Any], group: List[Dict[str, Any]]) -> bool:
    """True for an `openai` row that is a working Ollama's second API.

    Same process, same port, same models: one entry on the page is enough.
    """
    return (rec.get("provider") == "openai" and bool(rec.get("reachable")) and any(
        o.get("provider") == "ollama" and o.get("endpoint") == rec.get("endpoint") and o.get("reachable")
        for o in group))


def group_by_machine(results: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Rows sharing an address belong to one machine. Order follows `sort`."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for rec in results:
        groups.setdefault(_split_endpoint(rec)[0], []).append(rec)
    return list(groups.values())


# --- One function per provider: the short status (plain text), its dot (a CSS
# --- class: ok, idle or busy), and the HTML that goes below it ---

def _ollama_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    o, slug = rec["ollama"], _slug(rec)
    parts: List[str] = []
    loaded = o.get("loaded") or []
    if loaded:
        parts.append(f'<details id="ld-{slug}" data-count="{len(loaded)}" open>'
                     f'<summary>Running models (ps): {len(loaded)}</summary>')
        for m in loaded:
            gpu_frac = m.get("gpu_fraction")
            is_num = isinstance(gpu_frac, (int, float))
            gpu_pct = f"{int(round(gpu_frac * 100))}%" if is_num else "?"
            spill = ' — <span class="red-blink">SPILLED</span> &#129751;' if is_num and gpu_frac < 1.0 else ""
            parts.append(
                '<table class="model-table">'
                f'<thead><tr><th colspan="2">{html_escape(m.get("name") or "?")}</th></tr></thead><tbody>'
                f'<tr><td>&#128207; Size</td><td>{human_size(m.get("size"))}</td></tr>'
                f'<tr><td>&#x1F40F; VRAM</td><td>{human_size(m.get("size_vram"))} ({gpu_pct} GPU){spill}</td></tr>'
                f'<tr><td>&#9201; TTL</td><td>{human_ttl(m.get("ttl_seconds"))}</td></tr>'
                '</tbody></table>')
        parts.append("</details>")
    else:
        parts.append(f'<div id="ld-{slug}" data-count="0" hidden></div>')

    inv = o.get("downloaded") or []
    if inv:
        parts.append(f'<details id="dl-{slug}" data-count="{len(inv)}">'
                     f'<summary>Downloaded models (ls): {len(inv)}</summary>')
        for m in inv:
            rows = [(label, str(m[key]).strip()) for label, key in (
                ("&#127947; Parameters", "parameter_size"),
                ("&#128125; Quantization", "quantization"),
                ("&#128106; Family", "family")) if str(m.get(key) or "").strip()]
            rows.append(("&#128207; Size", human_size(m.get("size"))))
            parts.append(_model_table(str(m.get("name") or "?"), rows))
        parts.append("</details>")
    else:
        parts.append(f'<p id="dl-{slug}" data-count="0"><small>Downloaded models (ls): 0</small></p>')
    status = f"{len(loaded)} loaded" if loaded else "nothing loaded"
    return status, "ok" if loaded else "idle", "".join(parts)


def _openai_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    o, slug = rec["openai"], _slug(rec)
    parts: List[str] = []
    models = o.get("models") or []
    if models:
        parts.append(f'<details id="oa-{slug}" data-count="{len(models)}">'
                     f'<summary>Available models (v1): {len(models)}</summary>')
        for m in models:
            rows = [("owned_by", str(m["owned_by"]))] if m.get("owned_by") else []
            parts.append(_model_table(str(m.get("id") or "?"), rows))
        parts.append("</details>")
    else:
        parts.append(f'<p id="oa-{slug}" data-count="0"><small>Available models (v1): 0</small></p>')
    return "", "ok", "".join(parts)


def _rapidmlx_trouble(d: Dict[str, Any]) -> Optional[str]:
    """What a rapid-mlx that answers says is keeping it from working, if anything."""
    health = str(d.get("health") or "").strip()
    state = str((d.get("activity") or {}).get("state") or "").strip()
    if health and health.lower() not in ("healthy", "ok", "ready"):
        return health.replace("_", " ")
    # An embeddings-only server always reports "not_loaded" here, so that word
    # counts only if /health didn't answer.
    if state and state not in ("idle", "generating", "running") and not (state == "not_loaded" and health):
        return state.replace("_", " ")
    return None


def _rapidmlx_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    d, slug = rec["rapidmlx"], _slug(rec)
    models = d.get("models") or []
    trouble = _rapidmlx_trouble(d)
    dot = "busy" if trouble else "ok" if models else "idle"
    a = d.get("activity") or None
    rows: List[Tuple[str, str]] = []
    for m in models:
        badges = [text for key, text in (
            ("is_hybrid", "HYBRID — prefix cache suspect (#163)"),
            ("is_moe", "MoE"), ("supports_spec_decode", "spec-decode")) if m.get(key)]
        note = f' <small>{html_escape(" · ".join(badges))}</small>' if badges else ""
        rows.append(("Embedding" if m.get("is_embedding") else "Model",
                     f'<strong>{html_escape(str(m.get("id") or "?").rsplit("/", 1)[-1])}</strong>{note}'))
    if not a:
        why = html_escape(d.get("activity_unavailable") or "unknown")
        rows.append(("Activity", f'<span class="alarm">unavailable</span> <small>{why}</small>'))
        return trouble or "", dot, _facts(rows)

    delta = a.get("delta") or {}
    running, waiting = a.get("num_running") or 0, a.get("num_waiting") or 0
    if trouble:
        status = trouble
    elif delta.get("restarted"):
        status = "just restarted"
    elif running or waiting:
        status = f"{running} running, {waiting} waiting"
    elif delta.get("requests"):
        status = _plural(delta["requests"], "request") + " just now"
    else:
        status = "idle"

    total = a.get("total_requests_processed")
    if isinstance(total, int):
        up = a.get("uptime_s")
        started = f", {clock.span(up)} ago" if isinstance(up, (int, float)) else ""
        rows.append(("Requests", f"{total:,} since it started{started}"))
    pt, ct = a.get("total_prompt_tokens"), a.get("total_completion_tokens")
    if isinstance(pt, int) and isinstance(ct, int):
        rows.append(("Tokens", f"{pt:,} in · {ct:,} out"))
    mtl = a.get("metal") or {}
    if mtl.get("active_memory_gb") is not None:
        peak = mtl.get("peak_memory_gb")
        peak_txt = f" · peak {peak:.1f} GB" if isinstance(peak, (int, float)) else ""
        rows.append(("Memory", f"{mtl['active_memory_gb']:.1f} GB{peak_txt}"))
    c = a.get("cache") or {}
    if c.get("hit_rate") is not None:
        cell = f"{c['hit_rate'] * 100:.0f}% hits"
        util = c.get("memory_utilization")
        if isinstance(util, (int, float)):
            # Lifetime evictions are not a sign of trouble; a full cache is.
            full = f"{util * 100:.0f}% full"
            cell += " · " + (f'<span class="alarm">{full}</span>' if util > CACHE_NEARLY_FULL else full)
        rows.append(("Prompt cache", cell))

    extra = ""
    if models:
        extra = (f'<details id="rm-{slug}" data-count="{len(models)}"><summary>Model details</summary>')
        for m in models:
            mrows = [(label, str(m[key])) for label, key in (
                ("tools", "tool_call_parser"), ("reasoning", "reasoning_parser")) if m.get(key)]
            if m.get("context_length"):
                mrows.append(("context", f"{m['context_length']:,} tokens"))
            if m.get("aliases"):
                mrows.append(("also listed as", ", ".join(m["aliases"])))
            extra += _model_table(str(m.get("id") or "?"), mrows)
        extra += "</details>"
    return status, dot, _facts(rows) + extra


def _context(m: Dict[str, Any]) -> Optional[str]:
    n = m.get("context_length")
    if not isinstance(n, int) or n <= 0:
        return None
    return f"{n // 1000 if n % 1000 == 0 else n // 1024}k context"


def _slot_row(label: str, model: Optional[Dict[str, Any]], usage: Optional[Dict[str, Any]], clock: Clock,
              slot: Optional[Dict[str, Any]] = None, replacing: Optional[str] = None) -> str:
    """`usage` is None when llama-swap's log could not be read."""
    key = f'<span class="slot-key">{html_escape(label)}</span>'
    if model is None:
        n = len((slot or {}).get("targets") or [])
        return (f'<div class="slot empty" data-state="empty">{key}<div><span>Nothing loaded</span>'
                f'<small>{_plural(n, "model")} can fill it; the first request waits for one to load</small></div>'
                '<div class="slot-side"><small>Empty</small></div></div>')

    state = model.get("state")
    notes = [t for t in (_context(model),) if t]
    bar = ""
    if state == "ready":
        ready_for = clock.since(model.get("ready_since"))
        if ready_for:
            notes.append(f"ready for {ready_for}")
        tps, ago = (usage or {}).get("tokens_per_second"), clock.since((usage or {}).get("last_used"))
        side = (f"<span>{tps:.0f} tok/s</span>" if tps else "")
        if ago:
            side += f"<small>used {ago} ago</small>"
        elif usage is not None:
            side += "<small>not used yet</small>"
    else:
        if replacing:
            notes = [f"replacing {replacing}"]
        side = f'<span><i class="dot busy"></i>{"Loading" if state == "starting" else "Unloading"}</span>'
        if state == "starting":
            frac = model.get("loading_progress")
            bar = (f'<progress value="{frac:.2f}" max="1"></progress>'
                   if isinstance(frac, (int, float)) else "<progress></progress>")
    note = f'<small>{html_escape(" · ".join(notes))}</small>' if notes else ""
    return (f'<div class="slot" data-state="{html_escape(state)}">{key}'
            f'<div><strong>{html_escape(model.get("name") or model.get("id"))}</strong>{note}{bar}</div>'
            f'<div class="slot-side">{side}</div></div>')


def _hour_label(iso: str) -> str:
    epoch = _iso_to_epoch(iso)
    if epoch is None:
        return "?"
    start = datetime.fromtimestamp(epoch)
    return f"{start:%H:%M}–{start + timedelta(hours=1):%H:%M}"


def _hours_chart(slug: str, activity: Dict[str, Any]) -> str:
    hours = activity.get("hours") or []
    if not hours:
        return ""
    # More requests than the probe reads: the oldest hours have no count, and the
    # first one that does may be incomplete.
    counted = [h for h in hours if h["requests"] is not None]
    partial = counted[0] if counted and activity.get("truncated") else None
    peak = max((h["requests"] for h in counted), default=0)
    bars, rows = [], []
    for h in hours:
        if h["requests"] is None:
            tip = f"{_hour_label(h['start'])} · not counted"
            bars.append(f'<span class="hour" tabindex="0" data-tip="{tip}" aria-label="{tip}"></span>')
            rows.append(f"<tr><td>{_hour_label(h['start'])}</td><td colspan=\"2\">not counted</td></tr>")
            continue
        least = "at least " if h is partial else ""
        failed = f", {h['errors']} failed" if h.get("errors") else ""
        tip = f"{_hour_label(h['start'])} · {least}{_plural(h['requests'], 'request')}{failed}"
        height = round(h["requests"] / peak * 100) if peak else 0
        bars.append(f'<span class="hour" tabindex="0" data-tip="{html_escape(tip)}" aria-label="{html_escape(tip)}">'
                    f'<i style="height:{height}%"></i></span>')
        if h["requests"]:
            rows.append(f"<tr><td>{_hour_label(h['start'])}</td><td>{least}{h['requests']:,}</td><td>{h.get('errors', 0):,}</td></tr>")
    table = ("<table><thead><tr><th>Hour</th><th>Requests</th><th>Failed</th></tr></thead>"
             f"<tbody>{''.join(rows)}</tbody></table>") if rows else "<p><small>No requests.</small></p>"
    newest = f" · only the newest {sum(h['requests'] for h in counted):,} are counted" if partial else ""
    return (f'<p class="chart-title"><small>Requests per hour, last 24 h{newest}</small></p>'
            f'<div class="chart">{"".join(bars)}</div>'
            f'<div class="chart-axis"><small>{_hour_label(hours[0]["start"])[:5]} yesterday</small>'
            f'<small>busiest hour: {peak:,}</small><small>now</small></div>'
            f'<details id="hr-{slug}"><summary>Hours as a table</summary>{table}</details>')


def _llamaswap_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    d, slug = rec["llamaswap"], _slug(rec)
    models = {m["id"]: m for m in d.get("models") or []}
    slots = d.get("slots") or []
    activity = d.get("activity") or {}
    usage = activity.get("by_model") or {}

    def name(model_id: Optional[str]) -> Optional[str]:
        m = models.get(model_id or "")
        return (m.get("name") or m["id"]) if m else model_id

    parts = ['<div class="slots">']
    active = [m for m in models.values() if m.get("state") in ACTIVE_STATES]
    in_slots = {t for slot in slots for t in slot.get("targets") or []}
    shown = {slot.get(k) for slot in slots for k in ("model", "replacing")}
    for slot in slots:
        current = models.get(slot.get("model") or "")
        parts.append(_slot_row(slot["id"], current, usage.get(slot.get("model")), clock,
                               slot, name(slot.get("replacing"))))
        # llama-swap can keep several models of one slot up at once.
        for m in active:
            if m["id"] in (slot.get("targets") or []) and m["id"] not in shown:
                shown.add(m["id"])
                parts.append(_slot_row(slot["id"], m, usage.get(m["id"]), clock))
    for m in active:
        if m["id"] not in shown:
            parts.append(_slot_row("no slot", m, usage.get(m["id"]), clock))
    if not slots and not active:
        parts.append("<p><small>No model is loaded.</small></p>")
    parts.append("</div>")
    parts.append(_hours_chart(slug, activity))

    def listing(ids: List[str]) -> str:
        items = []
        for model_id in ids:
            m = models.get(model_id) or {"id": model_id}
            text = html_escape(name(model_id))
            if m.get("state") in ACTIVE_STATES:
                word = {"starting": "loading", "ready": "loaded", "stopping": "unloading"}[m["state"]]
                text = f"<strong>{text}</strong> · {word}"
            ctx = _context(m)
            items.append(f"<li>{text}{f' <small>{ctx}</small>' if ctx else ''}</li>")
        return "<ul>" + "".join(items) + "</ul>"

    parts.append(f'<details id="ls-{slug}" data-count="{len(models)}">'
                 f'<summary>All {_plural(len(models), "model")}{", by slot" if slots else ""}</summary>')
    for slot in slots:
        parts.append(f'<small class="slot-key">{html_escape(slot["id"])}</small>{listing(slot.get("targets") or [])}')
    rest = [i for i in models if i not in in_slots]
    if rest:
        parts.append(('<small class="slot-key">Not in a slot</small>' if slots else "") + listing(rest))
    parts.append("</details>")

    n = d.get("in_flight")
    status = "" if n is None else (_plural(n, "request") + " in flight" if n else "idle")
    return status, "ok" if any(m["state"] == "ready" for m in active) else "idle", "".join(parts)


def _whisper_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    models = rec["whisper"].get("models") or []
    count_langs = sum(len(m.get("languages") or []) for m in models)
    line = f"{len(models)} models across ~{count_langs} langs" if models else ""
    return "", "ok", f"<p><small>{line}</small></p>" if line else ""


def _piper_body(rec: Dict[str, Any], clock: Clock) -> Tuple[str, str, str]:
    voices = rec["piper"].get("voices") or []
    langs = {lg for v in voices for lg in (v.get("languages") or []) if isinstance(lg, str) and lg}
    line = f"{len(voices)} voices across {len(langs)} langs" if voices else ""
    return "", "ok", f"<p><small>{line}</small></p>" if line else ""


BODIES = {
    "ollama": _ollama_body, "openai": _openai_body, "rapidmlx": _rapidmlx_body,
    "llamaswap": _llamaswap_body, "whisper": _whisper_body, "piper": _piper_body,
}


def _software(rec: Dict[str, Any]) -> str:
    """Program and version, as the service reports them."""
    block = rec.get(rec.get("provider") or "") or {}
    return " ".join(str(block[k]).strip() for k in ("program", "server", "version") if block.get(k))


def _status_cell(rec: Dict[str, Any], text: str) -> str:
    # id/data-reachable/data-error-kind are stable, copy-independent markers for
    # tests and CSS. The visible wording is UI copy; nothing should key off it.
    err = rec.get("error") or {}
    attrs = f'id="status-{_slug(rec)}" data-reachable="{"true" if rec.get("reachable") else "false"}"'
    if not rec.get("reachable") and err:
        attrs += f' data-error-kind="{html_escape(err.get("kind"))}"'
    return f'<span class="status" {attrs}>{text}</span>'


def _render_service(rec: Dict[str, Any], group: List[Dict[str, Any]], clock: Clock) -> str:
    provider = rec.get("provider", "?")
    icon = ICONS.get(provider)
    icon_html = (f'<img src="/images/{icon}" alt="" width="20" height="20" loading="lazy">'
                 if icon else ('<span aria-hidden="true">&#x1F500;</span> ' if provider == "llamaswap" else ""))
    body = ""
    if rec.get("reachable"):
        status, dot = "", "ok"
        if provider in BODIES and rec.get(provider):
            status, dot, body = BODIES[provider](rec, clock)
        text = f'<i class="dot {dot}"></i>&#x2B06; Up{", " + html_escape(status) if status else ""}'
    else:
        kind = (rec.get("error") or {}).get("kind")
        text = f'<i class="dot bad"></i><strong>&#x2B07; NO</strong>{" — " + html_escape(kind) if kind else ""}'

    sub = [_split_endpoint(rec)[1], _software(rec), str(rec.get("description") or "")]
    if rec.get("hostname") != group[0].get("hostname"):
        sub.insert(0, str(rec.get("hostname") or "?"))
    sub_html = " · ".join(html_escape(t) for t in sub if t)
    # The second API of an Ollama shown here keeps its own status marker.
    shims = "".join(" · " + _status_cell(o, "also answers the OpenAI API") for o in group
                    if provider == "ollama" and o.get("endpoint") == rec.get("endpoint") and _is_merged_shim(o, group))
    return (f'<section class="service" data-provider="{html_escape(provider)}"><header>'
            f'<strong>{icon_html}{html_escape(KIND_NAMES.get(provider, provider))}</strong>{_status_cell(rec, text)}'
            f'</header><p class="service-sub"><small>{sub_html}{shims}</small></p>{body}</section>')


def _render_machine(group: List[Dict[str, Any]], clock: Clock) -> str:
    services = [r for r in group if not _is_merged_shim(r, group)]
    down = sum(not r.get("reachable") for r in services)
    if not down:
        status = '<i class="dot ok"></i>&#x2B06; Up'
    elif down == len(services):
        status = '<i class="dot bad"></i><strong>&#x2B07; NO</strong>'
    else:
        status = f'<i class="dot bad"></i>{down} of {len(services)} down'
    wide = " wide" if any(r.get("provider") == "llamaswap" for r in group) else ""
    return (f'<article class="machine{wide}"><header><div><h2>{html_escape(group[0].get("hostname", "?"))}</h2>'
            f'<small>{html_escape(_split_endpoint(group[0])[0])}</small></div>'
            f'<span class="status">{status}</span></header>'
            + "".join(_render_service(r, group, clock) for r in services) + "</article>")


# --- Above the cards ---

_ERROR_HINTS = {
    "refused": "The machine is on, but nothing is listening on that port.",
    "timeout": "No answer in time. The machine may be off, asleep or overloaded.",
    "no-route": "The machine can't be reached. It is probably off.",
    "dns": "That name can't be looked up. Check the spelling in the host list.",
    "auth": "It asks for an API key, which this monitor doesn't support.",
    "protocol": "Something answered, but not the way this kind of service should. Check the kind and port.",
}


def _notice(level: str, title: str, text: str) -> str:
    """title and text are HTML already escaped by the caller."""
    return f'<div class="notice {level}" role="status"><strong>{title}</strong><small>{text}</small></div>'


def _render_notices(env: Dict[str, Any], groups: List[List[Dict[str, Any]]], sweep_error: Optional[str]) -> str:
    out: List[str] = []
    if sweep_error:
        out.append(_notice("bad", "&#x26A0;&#xFE0F; Not updating",
                           f"The last check failed, so this page shows older results: {html_escape(sweep_error)}"))
    for group in groups:
        host = html_escape(group[0].get("hostname", "?"))
        services = [r for r in group if not _is_merged_shim(r, group)]
        down = [r for r in services if not r.get("reachable")]
        kinds = {(r.get("error") or {}).get("kind") for r in down}
        if len(down) > 1 and len(down) == len(services) and len(kinds) == 1 and kinds <= {"timeout", "no-route"}:
            # Say "the machine is off" once, not once per service.
            out.append(_notice("bad", f"&#x2B07; {host} is not answering",
                               f"None of its {len(down)} services can be reached. {_ERROR_HINTS[kinds.pop()]}"))
            continue
        for r in down:
            err = r.get("error") or {}
            hint, detail = _ERROR_HINTS.get(err.get("kind")), str(err.get("detail") or "")
            if not hint:
                hint = html_escape(detail or "Unknown error.")
            elif err.get("kind") == "protocol" and detail:
                if detail.startswith("HTTP 5"):
                    hint = "The service answered with an error."
                hint += f" ({html_escape(detail)})"
            name = html_escape(KIND_NAMES.get(r.get("provider"), r.get("provider")))
            out.append(_notice("bad", f"&#x2B07; {host} · {name} is not answering",
                               f'{html_escape(r.get("endpoint"))} — {hint}'))
    for group in groups:
        for r in group:
            for m in (r.get("llamaswap") or {}).get("models") or []:
                if m.get("state") == "starting":
                    where = [s["id"].upper() for s in r["llamaswap"].get("slots") or [] if m["id"] in (s.get("targets") or [])]
                    title = f'{html_escape(where[0] if where else group[0].get("hostname"))} is loading {html_escape(m.get("name") or m["id"])}'
                    out.append(_notice("busy", f"&#x25D0; {title}", "Requests for it wait until it is ready."))
    warnings = env.get("warnings") or []
    if warnings:
        out.append(_notice("busy", f"&#x26A0;&#xFE0F; {_plural(len(warnings), 'host list row')} skipped",
                           "<br>".join(html_escape(w) for w in warnings)))
    return "".join(out)


def _ready_models(rec: Dict[str, Any]) -> int:
    """Models that can answer without loading first."""
    if not rec.get("reachable"):
        return 0
    if rec.get("ollama"):
        return len(rec["ollama"].get("loaded") or [])
    if rec.get("rapidmlx"):
        return 0 if _rapidmlx_trouble(rec["rapidmlx"]) else len(rec["rapidmlx"].get("models") or [])
    if rec.get("llamaswap"):
        return sum(m.get("state") == "ready" for m in rec["llamaswap"].get("models") or [])
    return 0    # a plain OpenAI-compatible server doesn't say what is loaded


def _render_summary(groups: List[List[Dict[str, Any]]]) -> str:
    services = [r for g in groups for r in g if not _is_merged_shim(r, g)]
    up = sum(bool(r.get("reachable")) for r in services)
    down = len(services) - up

    def tile(label: str, value: str, note: str = "") -> str:
        return f"<article><small>{label}</small><strong>{value}</strong>{note}</article>"

    tiles = [tile("Services", f"{up} of {len(services)} up",
                  f"<small>{f'{down} not answering' if down else 'all answering'}</small>")]
    per_host = [(g[0].get("hostname", "?"), sum(map(_ready_models, g))) for g in groups]
    where = " · ".join(f"{n} on {html_escape(h)}" for h, n in per_host if n)
    tiles.append(tile("Models ready to answer", str(sum(n for _h, n in per_host)),
                      f"<small>{where or 'none loaded'}</small>"))
    for g in groups:
        for r in g:
            d = r.get("llamaswap")
            if not d:
                continue
            host = html_escape(r.get("hostname", "?"))
            if d.get("activity"):
                hours = d["activity"].get("hours") or []
                failed = sum(h.get("errors") or 0 for h in hours)
                total = f"{sum(h['requests'] or 0 for h in hours):,}{'+' if d['activity'].get('truncated') else ''}"
                tiles.append(tile(f"{host} requests, last 24 h", total,
                                  f"<small>{f'{failed:,} failed' if failed else 'none failed'}</small>"))
            if d.get("memory"):
                used, size = (_whole_gib(d["memory"].get(k)) for k in ("used_bytes", "total_bytes"))
                tiles.append(tile(f"{host} memory", f"{used} of {size} GB",
                                  f'<progress value="{used}" max="{size}"></progress>'))
    return f'<div class="summary">{"".join(tiles)}</div>'


def render_cards(env: Dict[str, Any], sweep_error: Optional[str] = None) -> Tuple[str, str]:
    """(page tag, cards HTML). The tag changes when, and only when, the page should."""
    results = env.get("results") or []
    clock = Clock(env.get("probed_at"))
    if results:
        groups = group_by_machine(results)
        # A machine with llama-swap has the most to show: it leads the wide column.
        cards = [("wide" if any(r.get("provider") == "llamaswap" for r in g) else "side", _render_machine(g, clock))
                 for g in groups]
        wide = "".join(html for col, html in cards if col == "wide")
        side = "".join(html for col, html in cards if col == "side")
        body = (f'<div class="machines split"><div>{wide}</div><div>{side}</div></div>' if wide and side
                else f'<div class="machines">{wide or side}</div>')
        inner = _render_summary(groups) + _render_notices(env, groups, sweep_error) + body
    else:
        inner = _render_notices(env, [], sweep_error) + '<p>No hosts to display. <a href="/hosts">Add a host</a></p>'
    basis = json.dumps([envelope_ptag(env), env.get("warnings") or [], sweep_error, clock.phrases])
    tag = sha256(basis.encode("utf-8")).hexdigest()
    return tag, f'<div id="host-cards">{inner}</div>'


def render_cards_fragment(env: Dict[str, Any]) -> str:
    return render_cards(env, get_sweep_error())[1]


def render_checked(env: Dict[str, Any]) -> str:
    """When the shown results were collected. Polled apart from the cards, which
    are not re-sent while nothing changes."""
    epoch = _iso_to_epoch(env.get("probed_at"))
    when = f"Checked {datetime.fromtimestamp(epoch):%H:%M:%S}" if epoch else "Not checked yet"
    if _cards_failing:
        return f'<span class="alarm">Cards not updating: server error</span> · {when}'
    return f"{when} · every {REFRESH_SECONDS} s"


def render_full_page(env: Dict[str, Any], title: Optional[str] = None) -> str:
    tag, fragment = render_cards(env, get_sweep_error())
    title = html_escape(title or PAGE_TITLE)
    # Keep opened sections open: `open` is the reader's, not the server's, so
    # the morph swap must leave it alone.
    # Error answers (ours or a proxy's) must not replace the cards: they carry no
    # new page tag, so the 304s that follow would leave the error on the page.
    htmx_config = html_escape(json.dumps({
        "morphIgnore": ["data-htmx-powered", "open"],
        "noSwap": [204, 304, "4xx", "5xx"],
    }))
    # Pico.css and HTMX 4 are vendored; the page needs no internet access.
    pico_css = "/pico.min.css"
    htmx_src = (
        "/htmax.js"
    )
    htmx_sri = (
        ""
    )

    page = f"""
<!doctype html>
<html lang=\"en\">
  <head>
    <meta charset=\"utf-8\"> 
    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
    <meta name=\"htmx-config\" content=\"{htmx_config}\">
    <title>{title}</title>
    <link rel=\"stylesheet\" href=\"{pico_css}\">
    <link rel=\"stylesheet\" href=\"/style.css\">
<!--
COMMENTED OUT ON PURPOSE BY JOSE 20260630 - replace htmx4 cdn with local downloaded htmax.js - DO NOT MODIFY
    <script src=\"{htmx_src}\" integrity=\"{htmx_sri}\" crossorigin=\"anonymous\"></script>
-->
    <script src=\"{htmx_src}\" crossorigin=\"anonymous\"></script>
    <script src=\"/hx-ptag.js\"></script>
  </head>
  <body> 
    <main class=\"container\">
      <div class=\"page-head\">
        <h1 class=\"page-title\">{title}</h1>
        <small><a href=\"/hosts\">Manage hosts</a> · <span id=\"checked\" hx-get=\"/fragment/checked\" hx-trigger=\"every {REFRESH_SECONDS}s\">{render_checked(env)}</span></small>
      </div>
      <div id=\"cards-root\"
           hx-ptag=\"{tag}\"
           hx-get=\"/fragment/hosts\"
           hx-trigger=\"every {REFRESH_SECONDS}s\"
           hx-indicator=\"#scan-indicator\"
           hx-swap=\"innerMorph\">
        {fragment}
      </div>
      <div id=\"scan-indicator\" aria-live=\"off\"><span class=\"dot\" aria-hidden=\"true\"></span> <small>scanning…</small></div>
      <p><small>Polling every {REFRESH_SECONDS}s. Powered by Python, HTMX4 & PicoCSS. v{VERSION}</small></p>
    </main>
  </body>
 </html>
"""
    return page


def _kind_label(kind: str) -> str:
    name = KIND_NAMES.get(kind, kind)
    return f"{name} ({kind.capitalize()})" if kind in ("whisper", "piper") else name


def render_hosts_page(hosts: List[Dict[str, Any]], form: Optional[Dict[str, Any]] = None,
                      error: Optional[str] = None, editable: bool = True) -> str:
    """The host list and its form. `form` holds the values to show: a host being
    edited (it has an `id`), or what was just sent and refused.

    Plain HTML forms, no htmx: nothing here refreshes, so nothing typed is lost.
    """
    if form is None:
        form = {"sort": max((h["sort"] for h in hosts), default=0) + 10}
    editing = form.get("id") is not None

    def value(key: str) -> str:
        return html_escape("" if form.get(key) is None else form[key])

    rows = []
    for h in hosts:
        what = f"{h['hostname']} · {_kind_label(h['kind'])} ({h['endpoint']})"
        current = ' aria-current="true"' if editing and str(form["id"]) == str(h["id"]) else ""
        rows.append(
            f'<tr{current}>'
            f'<td>{h["sort"]}</td><td><strong>{html_escape(h["hostname"])}</strong>'
            f'<br><small>{html_escape(h["description"])}</small></td>'
            f'<td>{html_escape(h["endpoint"])}</td><td>{html_escape(_kind_label(h["kind"]))}</td>'
            f'<td><div class="row-actions"><a href="/hosts?edit={h["id"]}" aria-label="Edit {html_escape(what)}">Edit</a>'
            f'<form method="post" action="/hosts/delete" data-ask="Delete {html_escape(what)}?" '
            f'onsubmit="return confirm(this.dataset.ask)"><input type="hidden" name="id" value="{h["id"]}">'
            f'<button class="outline secondary" aria-label="Delete {html_escape(what)}">Delete</button></form></div></td></tr>')
    table = ('<div class="overflow-auto"><table class="host-list"><thead><tr><th>Sort</th><th>Host</th><th>Endpoint</th>'
             f'<th>Kind</th><th></th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
             if rows else "<p>The list is empty. Add the first host below.</p>")
    chosen = str(form.get("kind") or "")
    options = "".join(f'<option value="{k}"{" selected" if k == chosen else ""}>{html_escape(_kind_label(k))}</option>'
                      for k in KIND_NAMES)
    id_field = f'<input type="hidden" name="id" value="{value("id")}">' if editing else ""
    cancel = ' <a href="/hosts">Cancel</a>' if editing else ""
    form_html = f"""
      <article class="host-form">
        <h2>{"Edit host" if editing else "Add a host"}</h2>
        <form method="post" action="/hosts/save">{id_field}
          <div class="grid">
            <label>Hostname <input name="hostname" value="{value("hostname")}" required placeholder="studio">
              <small>A label. Services at one address share a card.</small></label>
            <label>Endpoint <input name="endpoint" value="{value("endpoint")}" required placeholder="192.0.2.10:11434" autocapitalize="off" spellcheck="false">
              <small>host:port, without http://</small></label>
          </div>
          <div class="grid">
            <label>Kind <select name="kind" required><option value="">Choose…</option>{options}</select></label>
            <label>Sort <input name="sort" type="number" step="1" value="{value("sort")}" required>
              <small>Lower numbers come first.</small></label>
          </div>
          <label>Description <input name="description" value="{value("description")}"></label>
          <button>{"Save" if editing else "Add host"}</button>{cancel}
        </form>
      </article>"""
    body = table + form_html if editable else "<p>There is no host list to edit: this is the sample data of --fixture.</p>"
    notice = _notice("bad", "Nothing was changed", html_escape(error)) if error else ""
    title = html_escape(PAGE_TITLE)
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Hosts · {title}</title>
    <link rel="stylesheet" href="/pico.min.css">
    <link rel="stylesheet" href="/style.css">
  </head>
  <body>
    <main class="container">
      <div class="page-head">
        <h1 class="page-title">Hosts</h1>
        <small><a href="/">Back to {title}</a></small>
      </div>
      {notice}{body}
    </main>
  </body>
</html>
"""


def html_escape(s: Any) -> str:
    t = str(s)
    return (
        t.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#x27;")
    )


PAGE_TITLE = DEFAULT_TITLE      # --title replaces it at startup


# ------------------------- HTTP -------------------------

def _cards_for_poll() -> Tuple[str, str]:
    global _cards_failing
    try:
        cards = render_cards(get_envelope(), get_sweep_error())
    except Exception:
        _cards_failing = True
        raise
    _cards_failing = False
    return cards


class Handler(BaseHTTPRequestHandler):
    server_version = f"LLMFleetGUI/{VERSION}"

    def do_GET(self) -> None:  # noqa: N802
        try:
            if self.path == "/":
                self._send_html(HTTPStatus.OK, render_full_page(get_envelope()))
            elif self.path == "/fragment/hosts":
                # hx-ptag.js sends back the tag of what the page already shows.
                tag, fragment = _cards_for_poll()
                if self.headers.get("HX-PTag") == tag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("HX-PTag", tag)
                    self.end_headers()
                else:
                    self._send(HTTPStatus.OK, fragment.encode("utf-8"), "text/html; charset=utf-8", {"HX-PTag": tag})
            elif self.path == "/fragment/checked":
                self._send_html(HTTPStatus.OK, render_checked(get_envelope()))
            elif self.path == "/status.json":
                self._send(HTTPStatus.OK, json.dumps(get_envelope()).encode("utf-8"), "application/json; charset=utf-8")
            elif self.path.partition("?")[0] == "/hosts":
                self._get_hosts()
            elif self.path in STATIC_FILES:
                name, content_type = STATIC_FILES[self.path]
                self._send(HTTPStatus.OK, (HERE / name).read_bytes(), content_type)
            elif self.path.startswith("/images/"):
                # Serve icons from HERE/images (png only)
                name = Path(self.path).name
                img_path = (HERE / "images" / name)
                if img_path.exists() and img_path.suffix.lower() == ".png":
                    self._send(HTTPStatus.OK, img_path.read_bytes(), "image/png")
                else:
                    self._send_html(HTTPStatus.NOT_FOUND, "<h3>Not Found</h3>")
            else:
                self._send_html(HTTPStatus.NOT_FOUND, "<h3>Not Found</h3>")
        except Exception as e:
            # Convert unexpected errors into an intentional HTML error page (never raw traceback)
            self._send_html(HTTPStatus.INTERNAL_SERVER_ERROR, f"<h3>Server error</h3><p>{html_escape(e)}</p>")

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = self.headers.get("Content-Length") or ""
            if not length.isdigit() or int(length) > MAX_FORM_BYTES:
                self._send_html(HTTPStatus.BAD_REQUEST, "<h3>Bad request</h3>")
                return
            raw = self.rfile.read(int(length))
            if not self._from_this_site():
                self._send_html(HTTPStatus.FORBIDDEN, "<h3>Forbidden</h3><p>This form was sent from another site.</p>")
            elif HOSTS_DB is None or self.path not in ("/hosts/save", "/hosts/delete"):
                self._send_html(HTTPStatus.NOT_FOUND, "<h3>Not Found</h3>")
            else:
                sent = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
                self._change_hosts(HOSTS_DB, {k: v[0] for k, v in sent.items()})
        except Exception as e:
            self._send_html(HTTPStatus.INTERNAL_SERVER_ERROR, f"<h3>Server error</h3><p>{html_escape(e)}</p>")

    def _from_this_site(self) -> bool:
        """There is no login, so at least don't let other sites post here through
        the browser of someone who can reach this page. Browsers send one of these
        headers with every such form; curl sends neither and is let through."""
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site in ("same-origin", "none")
        origin = self.headers.get("Origin")
        return origin is None or urlsplit(origin).netloc == self.headers.get("Host")

    def _get_hosts(self) -> None:
        if HOSTS_DB is None:
            self._send_html(HTTPStatus.OK, render_hosts_page([], editable=False))
            return
        hosts = list_hosts(HOSTS_DB)
        wanted = parse_qs(urlsplit(self.path).query).get("edit", [None])[0]
        form = next((h for h in hosts if str(h["id"]) == wanted), None)
        if wanted and not form:
            self._send_html(HTTPStatus.NOT_FOUND, render_hosts_page(hosts, error="This host is no longer in the list."))
            return
        self._send_html(HTTPStatus.OK, render_hosts_page(hosts, form))

    def _change_hosts(self, db: Path, fields: Dict[str, str]) -> None:
        host_id = fields.get("id")
        try:
            if host_id is not None and not (host_id.isascii() and host_id.isdigit() and len(host_id) < 19):
                raise ValueError("this host is no longer in the list")
            if self.path == "/hosts/save":
                save_host(db, int(host_id) if host_id else None, fields)
            elif host_id:
                delete_host(db, int(host_id))
        except (ValueError, sqlite3.Error) as e:
            # Show the form again with what was typed.
            form = fields if self.path == "/hosts/save" else None
            self._send_html(HTTPStatus.BAD_REQUEST, render_hosts_page(list_hosts(db), form, str(e)))
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/hosts")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        # Keep logs quiet unless explicitly needed
        sys.stderr.write("%s - - [%s] %s\n" % (self.client_address[0], self.log_date_time_string(), format % args))

    def _send(self, status: HTTPStatus, body: bytes, content_type: str, headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: HTTPStatus, html: str) -> None:
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8")


# ------------------------- Background Probe -------------------------

def _probe_once_with(mod, hosts_path: Path, timeout: float = 3.0,
                     previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    # We call probe_fleet() — the importable function we added.
    # Function name used: probe_fleet
    func = getattr(mod, "probe_fleet", None)
    if not callable(func):
        # Fallback wrapper in case the module predates the refactor
        rows_fn = getattr(mod, "read_rows", None)
        run_fn = getattr(mod, "run_probe", None)
        if callable(rows_fn) and callable(run_fn):
            rows, _warns = rows_fn(str(hosts_path))
            return run_fn(rows, timeout=float(timeout))
        raise RuntimeError("probe module does not expose required API")
    extra = {"previous": previous} if previous else {}
    return func(str(hosts_path), timeout=float(timeout), **extra)


def start_probe_thread(mod, hosts_path: Path, stop_evt: threading.Event) -> None:
    def loop() -> None:
        while not stop_evt.is_set():
            _list_changed.clear()       # before reading the list, so no change is missed
            try:
                env = _probe_once_with(mod, hosts_path, previous=get_envelope())
                set_envelope(env)
                set_sweep_error(None)
            except Exception as e:
                # On error, keep previous envelope and try again later
                set_sweep_error(str(e))
                sys.stderr.write(f"probe error: {e}\n")
            # Sleep in small slices to react faster to shutdown and to a changed list
            for _ in range(int(REFRESH_SECONDS * 10)):
                if stop_evt.is_set() or _list_changed.is_set():
                    break
                time.sleep(0.1)

    t = threading.Thread(target=loop, name="probe-thread", daemon=True)
    t.start()


# ------------------------- Main -------------------------

def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="LLM Fleet Monitor — tiny stdlib GUI")
    p.add_argument("--fixture", action="store_true", help="Serve HERE/sample.json instead of probing")
    p.add_argument("--db", type=str, default=str(DEFAULT_DB), help="Host list database, edited at /hosts (default: HERE/llm-fleet.db; created if missing)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port to bind (default 8766)")
    p.add_argument("--host", type=str, default=HOST, help=f"Address to bind (default {HOST}). 0.0.0.0 opens it to the whole network, without a login")
    p.add_argument("--title", type=str, default=DEFAULT_TITLE, help=f"Page title and heading (default: {DEFAULT_TITLE})")
    p.add_argument("--version", action="version", version=f"LLM Fleet Monitor {VERSION}")
    args = p.parse_args(argv)
    global PAGE_TITLE, HOSTS_DB, PROBE
    PAGE_TITLE = args.title
    HOSTS_DB = None

    hosts_path = Path(args.db).resolve()

    if args.fixture:
        # Fixture mode: serve sample.json (or an empty envelope fallback)
        try:
            with open(FIXTURE_JSON, "r", encoding="utf-8") as f:
                env = json.load(f)
        except FileNotFoundError:
            # Graceful fallback if sample.json is absent
            env = {"schema_version": 5, "probed_at": None, "results": []}
        set_envelope(env)
        mod = None
    else:
        # Create the list if needed (one-line message on failure, no traceback)
        try:
            open_hosts(hosts_path).close()
        except sqlite3.Error as e:
            print(f"cannot open the host list {hosts_path}: {e}")
            return 2
        # Import probe by absolute path
        try:
            mod = import_probe_module(PROBE_PATH)
        except Exception as e:
            print(f"failed to import probe: {PROBE_PATH} — {e}")
            return 2
        HOSTS_DB, PROBE = hosts_path, mod
        # Initial probe before serving so first page isn't empty
        try:
            env = _probe_once_with(mod, hosts_path)
            set_envelope(env)
        except Exception as e:
            # Don't crash the server on initial failure; show zero-state page
            sys.stderr.write(f"initial probe failed: {e}\n")
            set_sweep_error(str(e))
            set_envelope({"schema_version": 5, "probed_at": None, "results": []})

    # Start background refresher if not in fixture mode
    stop_evt = threading.Event()
    if not args.fixture and mod is not None:
        start_probe_thread(mod, hosts_path, stop_evt)

    # HTTP server
    srv = ThreadingHTTPServer((args.host, int(args.port)), Handler)
    # Ensure request handler threads don't block process exit on shutdown
    try:
        srv.daemon_threads = True  # type: ignore[attr-defined]
    except Exception:
        pass
    sa = srv.socket.getsockname()
    print(f"Serving on http://{sa[0]}:{sa[1]}")

    # Graceful shutdown on SIGINT/SIGTERM (best-effort).
    # NOTE: srv.shutdown() blocks until serve_forever() returns, so it must NOT be
    # called from the signal handler — handlers run on the main thread, which is
    # exactly where serve_forever() is blocked, producing a deadlock. Run it on a
    # separate thread so the main thread can unwind out of serve_forever().
    def _shutdown(*_a):
        stop_evt.set()
        threading.Thread(target=srv.shutdown, name="shutdown", daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        try:
            if sig is not None:
                signal.signal(sig, _shutdown)
        except Exception:
            pass

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        # Graceful Ctrl-C shutdown like any other program
        print("\nShutting down…")
        try:
            _shutdown()
        except Exception:
            pass
    finally:
        stop_evt.set()
        try:
            srv.server_close()
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())