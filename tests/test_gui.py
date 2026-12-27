# tests/test_gui.py
from __future__ import annotations

import http.client
import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "gui.py"


def load_gui_module():
    spec = importlib.util.spec_from_file_location("gui", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None
    assert spec.loader is not None

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gui = load_gui_module()


class TestGuiCache(unittest.TestCase):
    def test_set_and_get_envelope_returns_copy(self):
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [{"hostname": "host1"}],
        }

        gui.set_envelope(env)
        got = gui.get_envelope()
        got["results"][0]["hostname"] = "changed"

        self.assertEqual(gui.get_envelope()["results"][0]["hostname"], "host1")

    def test_envelope_ptag_is_stable_for_same_results(self):
        env1 = {"schema_version": 5, "probed_at": "a", "results": [{"hostname": "h"}]}
        env2 = {"schema_version": 5, "probed_at": "b", "results": [{"hostname": "h"}]}

        self.assertEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

    def test_envelope_ptag_changes_when_results_change(self):
        env1 = {"results": [{"hostname": "h1"}]}
        env2 = {"results": [{"hostname": "h2"}]}

        self.assertNotEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))


class TestGuiHumanizers(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(gui.human_size(None), "?")
        self.assertEqual(gui.human_size(999), "999 B")
        self.assertEqual(gui.human_size(1_500_000), "1.5 MB")
        self.assertEqual(gui.human_size(2_000_000_000), "2.0 GB")

    def test_human_ttl(self):
        self.assertEqual(gui.human_ttl(None), "?")
        self.assertEqual(gui.human_ttl("forever"), "forever")
        self.assertEqual(gui.human_ttl(5), "5s")
        self.assertEqual(gui.human_ttl(65), "1m5s")
        self.assertEqual(gui.human_ttl(3661), "1h1m")
        self.assertEqual(gui.human_ttl("bad"), "?")

    def test_html_escape(self):
        self.assertEqual(
            gui.html_escape("<tag attr='x'>&\""),
            "&lt;tag attr=&#x27;x&#x27;&gt;&amp;&quot;",
        )


class TestGuiRendering(unittest.TestCase):
    def test_render_cards_fragment_empty_state(self):
        html = gui.render_cards_fragment({"schema_version": 5, "probed_at": None, "results": []})

        self.assertIn('id="host-cards"', html)
        self.assertIn("No hosts to display.", html)

    def test_render_cards_fragment_escapes_host_data(self):
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "<host>",
                    "description": "A&B",
                    "provider": "ollama",
                    "endpoint": "127.0.0.1:11434",
                    "reachable": True,
                    "latency_ms": 12,
                    "ollama": {"version": "1.0", "loaded": [], "downloaded": []},
                }
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn("&lt;host&gt;", html)
        self.assertIn("A&amp;B", html)
        # Reachability state is asserted via the stable id/data-reachable
        # marker, not display copy — the visible wording (was "Up?", now
        # mid-migration to an emoji treatment) is UI copy in flux and isn't
        # what this test should be pinned to. id is keyed on (endpoint,
        # provider), not the (deliberately unusual/untrusted) "<host>"
        # hostname in this fixture.
        self.assertIn('id="status-127-0-0-1-11434-ollama"', html)
        self.assertIn('data-reachable="true"', html)
        self.assertIn("1.0", html)

    def test_render_cards_fragment_unreachable_state(self):
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "gpu-box",
                    "description": "",
                    "provider": "ollama",
                    "endpoint": "127.0.0.1:11434",
                    "reachable": False,
                    "latency_ms": None,
                    "error": {"kind": "timeout", "detail": "timed out"},
                }
            ],
        }

        html = gui.render_cards_fragment(env)

        # id keyed on (endpoint, provider), not the "gpu-box" hostname.
        self.assertIn('id="status-127-0-0-1-11434-ollama"', html)
        self.assertIn('data-reachable="false"', html)
        self.assertIn('data-error-kind="timeout"', html)

    def test_render_full_page_contains_fragment_and_polling_route(self):
        html = gui.render_full_page({"schema_version": 5, "probed_at": None, "results": []})

        self.assertIn("LLM Fleet Monitor", html)
        self.assertIn('hx-get="/fragment/hosts"', html)
        self.assertIn("/htmax.js", html)

    def test_render_details_have_stable_ids_from_endpoint(self):
        # hostname is deliberately weird/free-text here ("GPU Box #1") to
        # prove it plays no part in id generation any more — only
        # (endpoint, provider) does.
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "GPU Box #1",
                    "description": "",
                    "provider": "ollama",
                    "endpoint": "127.0.0.1:11434",
                    "reachable": True,
                    "latency_ms": 12,
                    "ollama": {
                        "version": "1.0",
                        "loaded": [
                            {"name": "m1", "size": 1, "size_vram": 1, "gpu_fraction": 1.0, "ttl_seconds": 65}
                        ],
                        "downloaded": [{"name": "m1"}],
                    },
                }
            ],
        }

        html = gui.render_cards_fragment(env)
        self.assertIn('id="ld-127-0-0-1-11434-ollama"', html)
        self.assertIn('id="dl-127-0-0-1-11434-ollama"', html)
        self.assertIn('data-count="1"', html)
        # Old hostname-derived id format must not reappear.
        self.assertNotIn('id="ld-gpu-box', html)
        self.assertNotIn('id="dl-gpu-box', html)

    def test_render_cards_fragment_ollama_empty_loaded_and_downloaded_share_ids(self):
        # Same gap as openai's empty-inventory branch had: the empty-state
        # "nothing running" / "0 downloaded" branches must still carry
        # ld-{slug}/dl-{slug} ids and data-count="0", not just the non-empty
        # <details> branches.
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "gpu-box",
                    "description": "",
                    "provider": "ollama",
                    "endpoint": "127.0.0.1:11434",
                    "reachable": True,
                    "latency_ms": 12,
                    "ollama": {"version": "1.0", "loaded": [], "downloaded": []},
                }
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn('id="ld-127-0-0-1-11434-ollama"', html)
        self.assertIn('id="dl-127-0-0-1-11434-ollama"', html)
        # Both blocks are empty, so both data-count="0" markers should appear.
        self.assertEqual(html.count('data-count="0"'), 2)

    def test_render_cards_fragment_openai_provider(self):
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "llamabox",
                    "description": "llama.cpp on the NUC",
                    "provider": "openai",
                    "endpoint": "192.168.1.40:8080",
                    "reachable": True,
                    "latency_ms": 25,
                    "openai": {
                        "server": "llama.cpp",
                        "models": [
                            {"id": "qwen2.5-coder-14b", "owned_by": None},
                            {"id": "gemma-2-9b", "owned_by": "google"},
                        ],
                    },
                }
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn("llamabox", html)
        self.assertIn("llama.cpp", html)
        # Identify/verify the models block via id + data-count, not display
        # copy — "Downloaded models" (non-empty) and "Available models"
        # (empty) label the same concept differently, so tests shouldn't
        # depend on either wording to know the block is there and populated.
        self.assertIn('id="oa-192-168-1-40-8080-openai"', html)
        self.assertIn('data-count="2"', html)
        self.assertIn("qwen2.5-coder-14b", html)
        self.assertIn("gemma-2-9b", html)
        self.assertIn("google", html)

    def test_render_cards_fragment_openai_provider_empty_models_shares_id(self):
        # The empty-inventory branch must expose the same id/data-count
        # contract as the populated branch above, even though its display
        # copy ("Available models") differs from the populated branch's
        # ("Downloaded models").
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "llamabox",
                    "description": "llama.cpp on the NUC",
                    "provider": "openai",
                    "endpoint": "192.168.1.40:8080",
                    "reachable": True,
                    "latency_ms": 25,
                    "openai": {"server": "llama.cpp", "models": []},
                }
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn('id="oa-192-168-1-40-8080-openai"', html)
        self.assertIn('data-count="0"', html)

    def test_render_cards_fragment_same_hostname_same_provider_no_id_collision(self):
        # Reproduces the real bug (two studio rows in production: native
        # llama.cpp on :8000 and Ollama's OpenAI-compat shim on :11434, same
        # hostname, same provider). hostname is user-configurable free text
        # with no uniqueness guarantee, so it must play no part in id
        # generation — only (endpoint, provider) does.
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "studio",
                    "description": "native llama.cpp",
                    "provider": "openai",
                    "endpoint": "192.0.2.10:8000",
                    "reachable": True,
                    "latency_ms": 10,
                    "openai": {"server": "llama.cpp", "models": [{"id": "m1", "owned_by": None}]},
                },
                {
                    "hostname": "studio",
                    "description": "OpenAI-compatible via Ollama",
                    "provider": "openai",
                    "endpoint": "192.0.2.10:11434",
                    "reachable": True,
                    "latency_ms": 12,
                    "openai": {"server": "ollama", "models": [{"id": "m2", "owned_by": None}]},
                },
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn('id="oa-192-0-2-10-8000-openai"', html)
        self.assertIn('id="oa-192-0-2-10-11434-openai"', html)
        self.assertIn('id="status-192-0-2-10-8000-openai"', html)
        self.assertIn('id="status-192-0-2-10-11434-openai"', html)

        # General invariant: no id attribute value repeats anywhere in the
        # fragment, for any of the two rows' ld-/dl-/oa-/status- ids.
        ids = re.findall(r'id="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), f"duplicate DOM ids: {ids}")

    def test_render_cards_fragment_same_endpoint_different_provider_no_id_collision(self):
        # The OTHER real case: Ollama serves its native API and an
        # OpenAI-compatible /v1/models shim on the SAME port, so a fleet can
        # legitimately probe the identical host:port as two different
        # providers (one row as ollama, one as openai). endpoint alone
        # would collide here; only status-{slug} is at risk since ld-/dl-/oa-
        # already carry a provider-specific prefix, but provider is folded
        # into the shared slug for all four rather than special-casing one.
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "studio",
                    "description": "Ollama native API",
                    "provider": "ollama",
                    "endpoint": "192.0.2.10:11434",
                    "reachable": True,
                    "latency_ms": 10,
                    "ollama": {"version": "0.31.1", "loaded": [], "downloaded": []},
                },
                {
                    "hostname": "studio",
                    "description": "OpenAI-compatible shim via Ollama, same port",
                    "provider": "openai",
                    "endpoint": "192.0.2.10:11434",
                    "reachable": True,
                    "latency_ms": 11,
                    "openai": {"server": "ollama", "models": []},
                },
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn('id="status-192-0-2-10-11434-ollama"', html)
        self.assertIn('id="status-192-0-2-10-11434-openai"', html)

        ids = re.findall(r'id="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), f"duplicate DOM ids: {ids}")

    def test_render_cards_fragment_whisper_and_piper_summary(self):
        # Whisper: 1 installed model across 99 langs; Piper: 3 voices across 2 langs.
        # RECONSTRUCTED — the uploaded file had this method's body replaced by an
        # unrelated, mis-indented fragment (see test_probe_once_uses_probe_fleet_when_available
        # below for where that fragment actually belongs). Body rebuilt from gui.py's
        # actual whisper/piper rendering strings ("{n} models across ~{k} langs",
        # "{n} voices across {m} langs") rather than recovered — please double-check.
        env = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "hostname": "voice-stt",
                    "description": "Whisper STT",
                    "provider": "whisper",
                    "endpoint": "127.0.0.1:10300",
                    "reachable": True,
                    "latency_ms": 5,
                    "whisper": {
                        "program": "mlx-whisper",
                        "version": "1.4.0",
                        "models": [
                            {
                                "name": "whisper-large-v3-turbo",
                                "languages": [f"lang{i}" for i in range(99)],
                            }
                        ],
                    },
                },
                {
                    "hostname": "voice-tts",
                    "description": "Piper TTS",
                    "provider": "piper",
                    "endpoint": "127.0.0.1:10200",
                    "reachable": True,
                    "latency_ms": 8,
                    "piper": {
                        "program": "piper",
                        "version": "2.2.2",
                        "voices": [
                            {"name": "en_US-amy-low", "languages": ["en_US"]},
                            {"name": "en_US-amy-medium", "languages": ["en_US"]},
                            {"name": "es_ES-carlfm-x_low", "languages": ["es_ES"]},
                        ],
                    },
                },
            ],
        }

        html = gui.render_cards_fragment(env)

        self.assertIn("1 models across ~99 langs", html)
        self.assertIn("3 voices across 2 langs", html)

    def test_probe_once_uses_probe_fleet_when_available(self):
        # RECONSTRUCTED — this is the fragment that was incorrectly spliced into
        # test_render_cards_fragment_whisper_and_piper_summary above (missing its
        # enclosing `class FakeModule:` / `@staticmethod`, which is why it threw
        # IndentationError). Logic and assertions are unchanged from the upload,
        # just given back its own method and proper structure.
        class FakeModule:
            @staticmethod
            def probe_fleet(csv_path, timeout):
                return {"csv_path": csv_path, "timeout": timeout, "results": []}

        result = gui._probe_once_with(FakeModule(), Path("fleet.csv"), timeout=2.5)

        self.assertEqual(result["csv_path"], "fleet.csv")
        self.assertEqual(result["timeout"], 2.5)

    def test_probe_once_falls_back_to_read_rows_and_run_probe(self):
        class FakeModule:
            @staticmethod
            def read_rows(csv_path):
                return ["row"], []

            @staticmethod
            def run_probe(rows, timeout):
                return {"rows": rows, "timeout": timeout}

        result = gui._probe_once_with(FakeModule(), Path("fleet.csv"), timeout=1.0)

        self.assertEqual(result, {"rows": ["row"], "timeout": 1.0})

    def test_main_starts_with_an_empty_list_when_there_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp).resolve() / "new.db"
            with patch.object(gui, "ThreadingHTTPServer"), patch.object(gui, "start_probe_thread"), \
                    patch.object(gui, "HOSTS_DB", None), patch.object(gui, "PROBE", None):
                code = gui.main(["--db", str(db), "--port", "0"])
                self.assertEqual(gui.HOSTS_DB, db)
            self.assertEqual(gui.list_hosts(db), [])

        self.assertEqual(code, 0)
        self.assertEqual(gui.get_envelope()["results"], [])
        self.assertIsNone(gui.get_sweep_error())

    def test_main_returns_2_when_the_list_cannot_be_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            not_a_db = Path(tmp) / "hosts.csv"
            not_a_db.write_text("sort,hostname,description,endpoint,kind\n" * 5, encoding="utf-8")
            for path in (not_a_db, Path(tmp) / "missing" / "hosts.db"):
                with patch.object(gui, "ThreadingHTTPServer"):
                    self.assertEqual(gui.main(["--db", str(path)]), 2, path)

    def test_fixture_mode_loads_empty_envelope_when_fixture_missing(self):
        class FakeServer:
            daemon_threads = False

            def __init__(self, *args, **kwargs):
                self.socket = self

            def getsockname(self):
                return ("127.0.0.1", 0)

            def serve_forever(self):
                return None

            def server_close(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            missing_fixture = Path(tmp) / "missing.json"
            with patch.object(gui, "FIXTURE_JSON", missing_fixture):
                with patch.object(gui, "ThreadingHTTPServer", FakeServer):
                    code = gui.main(["--fixture", "--port", "0"])

        self.assertEqual(code, 0)
        self.assertEqual(gui.get_envelope()["results"], [])


def record(provider, block, endpoint="192.0.2.5:7999", hostname="studio", **extra):
    rec = {"sort": 1, "hostname": hostname, "description": "", "endpoint": endpoint, "provider": provider,
           "reachable": block is not None, "latency_ms": 1, "error": None, provider: block}
    rec.update(extra)
    return rec


def down(kind, endpoint, provider="ollama", hostname="box", error=None):
    return record(provider, None, endpoint, hostname, error=error or {"kind": kind, "detail": "raw detail"})


def envelope(*results, **extra):
    return dict({"schema_version": 5, "probed_at": "2026-01-02T12:00:00+00:00", "results": list(results)}, **extra)


def swap_block(state_a="ready", state_b="stopped"):
    def model(i, state):
        return {"id": i, "name": f"Model {i}", "context_length": 64000, "state": state,
                "ready_since": "2026-01-01T07:00:00Z" if state == "ready" else None, "loading_progress": None}
    current = "b" if state_b == "starting" else "a" if state_a == "ready" else None
    return {
        "version": "v266", "in_flight": 0, "memory": {"used_bytes": 32 * 1024 ** 3, "total_bytes": 64 * 1024 ** 3},
        "slots": [{"id": "large", "name": None, "strategy": "warm", "targets": ["a", "b"], "model": current,
                   "replacing": "a" if state_a == "stopping" else None}],
        "models": [model("a", state_a), model("b", state_b)],
        "activity": {"last_id": 1, "truncated": False,
                     "hours": [{"start": "2026-01-02T11:00:00+00:00", "requests": 3, "errors": 1}],
                     "by_model": {"a": {"last_used": "2026-01-02T11:00:00Z", "tokens_per_second": 91.0}}},
    }


class TestLlamaSwapCard(unittest.TestCase):
    def test_ready_slot(self):
        html = gui.render_cards_fragment(envelope(record("llamaswap", swap_block())))
        self.assertIn('data-state="ready"', html)
        for text in ("Model a", "ready for 1 d 5 h", "91 tok/s", "used 1 h ago", "32 of 64 GB", "1 failed"):
            self.assertIn(text, html)

    def test_empty_slot(self):
        html = gui.render_cards_fragment(envelope(record("llamaswap", swap_block("stopped"))))
        self.assertIn('data-state="empty"', html)

    def test_swap_in_progress_is_shown_and_announced(self):
        html = gui.render_cards_fragment(envelope(record("llamaswap", swap_block("stopping", "starting"))))
        self.assertIn('data-state="starting"', html)
        self.assertIn("replacing Model a", html)
        self.assertIn("LARGE is loading Model b", html)

    def test_a_swap_changes_the_tag(self):
        before = gui.render_cards(envelope(record("llamaswap", swap_block())))[0]
        after = gui.render_cards(envelope(record("llamaswap", swap_block("stopping", "starting"))))[0]
        self.assertNotEqual(before, after)

    def test_card_survives_missing_extras(self):
        block = dict(swap_block(), version=None, in_flight=None, memory=None, activity=None)
        self.assertIn("Model a", gui.render_cards_fragment(envelope(record("llamaswap", block))))

    def test_every_loaded_model_of_a_slot_gets_a_row(self):
        block = swap_block("ready", "ready")
        block["slots"].append({"id": "other", "targets": ["b"], "model": "b", "replacing": None})
        html = gui.render_cards_fragment(envelope(record("llamaswap", block)))
        self.assertEqual(html.count('data-state="ready"'), 2)       # b is not repeated under "large"
        del block["slots"][1]
        html = gui.render_cards_fragment(envelope(record("llamaswap", block)))
        self.assertEqual(html.count('data-state="ready"'), 2)
        self.assertEqual(html.count('<span class="slot-key">large</span>'), 2)

    def test_not_used_yet_is_said_only_when_known(self):
        block = swap_block()
        block["activity"]["by_model"]["a"] = {"last_used": None, "tokens_per_second": None}
        self.assertIn("not used yet", gui.render_cards_fragment(envelope(record("llamaswap", block))))
        for activity in (None, dict(block["activity"], by_model={})):
            html = gui.render_cards_fragment(envelope(record("llamaswap", dict(block, activity=activity))))
            self.assertIn("Model a", html)
            self.assertNotIn("not used yet", html)

    def test_hours_that_were_not_read_say_so(self):
        block = swap_block()
        block["activity"].update(truncated=True, hours=[
            {"start": "2026-01-02T09:00:00+00:00", "requests": None, "errors": None},
            {"start": "2026-01-02T10:00:00+00:00", "requests": 1200, "errors": 0},
            {"start": "2026-01-02T11:00:00+00:00", "requests": 3795, "errors": 2}])
        html = gui.render_cards_fragment(envelope(record("llamaswap", block)))
        for text in ("· not counted", "at least 1,200 requests", "· 3,795 requests, 2 failed",
                     "only the newest 4,995 are counted", "<strong>4,995+</strong>"):
            self.assertIn(text, html)

    def test_model_names_are_escaped(self):
        block = swap_block()
        block["models"][0]["name"] = "<script>x</script>"
        self.assertNotIn("<script>", gui.render_cards_fragment(envelope(record("llamaswap", block))))


class TestPageTag(unittest.TestCase):
    def at(self, probed_at, **block_changes):
        block = dict(swap_block(), **block_changes)
        return gui.render_cards(dict(envelope(record("llamaswap", block)), probed_at=probed_at))[0]

    def test_tag_holds_while_nothing_visible_changes(self):
        a = self.at("2026-01-02T12:00:10+00:00")
        b = self.at("2026-01-02T12:00:20+00:00", memory={"used_bytes": 32 * 1024 ** 3 + 9_000_000, "total_bytes": 64 * 1024 ** 3})
        self.assertEqual(a, b)

    def test_tag_moves_when_a_relative_time_on_the_page_does(self):
        self.assertNotEqual(self.at("2026-01-02T12:00:00+00:00"), self.at("2026-01-02T13:00:00+00:00"))

    def test_tag_moves_when_checking_fails_or_rows_are_skipped(self):
        env = envelope(record("llamaswap", swap_block()))
        tags = {gui.render_cards(env)[0], gui.render_cards(env, "broken")[0], gui.render_cards(dict(env, warnings=["w"]))[0]}
        self.assertEqual(len(tags), 3)


class TestMachinesAndNotices(unittest.TestCase):
    def test_rows_with_one_address_share_a_card(self):
        html = gui.render_cards_fragment(envelope(
            down("refused", "192.0.2.1:1"), down("refused", "192.0.2.1:2", "openai"), down("refused", "192.0.2.2:1")))
        self.assertEqual(html.count('<article class="machine'), 2)

    def test_ollama_and_its_openai_api_count_as_one_service(self):
        html = gui.render_cards_fragment(envelope(
            record("ollama", {"version": "1", "loaded": [], "downloaded": []}, "192.0.2.1:11434"),
            record("openai", {"server": None, "models": [{"id": "m", "owned_by": None}]}, "192.0.2.1:11434")))
        self.assertIn("1 of 1 up", html)
        self.assertEqual(html.count('<section class="service"'), 1)

    def test_a_failing_openai_api_is_not_hidden_by_a_working_ollama(self):
        html = gui.render_cards_fragment(envelope(
            record("ollama", {"version": "1", "loaded": [], "downloaded": []}, "192.0.2.1:11434"),
            down("auth", "192.0.2.1:11434", "openai")))
        self.assertIn("1 of 2 up", html)

    def test_a_machine_that_is_off_is_reported_once(self):
        html = gui.render_cards_fragment(envelope(
            down("no-route", "192.0.2.1:1"), down("no-route", "192.0.2.1:2", "openai")))
        self.assertEqual(html.count('class="notice bad"'), 1)
        self.assertIn("probably off", html)

    def test_an_http_error_is_shown_as_such(self):
        def notice(detail):
            return gui.render_cards_fragment(envelope(down("protocol", "192.0.2.1:1", error={"kind": "protocol", "detail": detail})))
        self.assertIn("answered with an error. (HTTP 503: Service Unavailable)", notice("HTTP 503: Service Unavailable"))
        self.assertIn("Check the kind and port. (HTTP 404: &lt;b&gt;)", notice("HTTP 404: <b>"))

    def test_skipped_rows_and_failed_sweeps_are_visible(self):
        self.assertIn("line 4: &lt;bad&gt;", gui.render_cards_fragment(envelope(warnings=["line 4: <bad>"])))
        gui.set_sweep_error("CSV missing required column(s): kind")
        try:
            self.assertIn("CSV missing required column(s): kind", gui.render_cards_fragment(envelope()))
        finally:
            gui.set_sweep_error(None)


class TestRapidMlxCard(unittest.TestCase):
    def html(self, **cache):
        cache = dict({"hits": 9, "misses": 1, "hit_rate": 0.9, "evictions": 325, "entry_count": 8, "memory_utilization": 0.52}, **cache)
        return gui.render_cards_fragment(envelope(record("rapidmlx", {
            "server": "uvicorn", "health": "healthy", "model_count": 1,
            "models": [{"id": "org/m", "aliases": ["m2"], "context_length": 1000}],
            "activity": {"uptime_s": 90000, "total_requests_processed": 5, "cache": cache, "metal": {"active_memory_gb": 5.19}},
        })))

    def card(self, health, **activity):
        return gui.render_cards_fragment(envelope(record("rapidmlx", {
            "health": health, "models": [{"id": "m"}], "activity": activity or None})))

    def test_a_server_that_is_not_ready_does_not_look_ready(self):
        for health, activity, word in (
                ("loading", {"state": "idle"}, "loading"), ("blocked", {}, "blocked"),
                ("healthy", {"state": "error"}, "error"), (None, {"state": "not_loaded"}, "not loaded")):
            with self.subTest(word=word):
                html = self.card(health, **activity)
                self.assertIn(f'<i class="dot busy"></i>&#x2B06; Up, {word}<', html)
                self.assertIn("<strong>0</strong><small>none loaded", html)

    def test_a_working_server_is_not_flagged(self):
        # An embeddings-only server says "not_loaded" while it works.
        for health, state in (("healthy", "idle"), (None, "generating"), ("OK", "idle"), ("healthy", "not_loaded")):
            with self.subTest(health=health, state=state):
                html = self.card(health, state=state)
                self.assertIn('<i class="dot ok"></i>&#x2B06; Up, idle<', html)
                self.assertIn("1 on studio", html)

    def test_what_the_server_sends_is_escaped(self):
        bad = "<img src=x onerror=1>"
        for html in (self.card("healthy", state="idle", num_running=bad), self.card(bad), self.card("healthy", state=bad)):
            self.assertNotIn("<img src=x", html)
            self.assertIn("&lt;img src=x", html)

    def test_lifetime_evictions_raise_no_alarm(self):
        self.assertNotIn("alarm", self.html())
        self.assertIn('class="alarm"', self.html(memory_utilization=0.9))

    def test_card_has_icon_and_alias(self):
        self.assertIn("/images/OpenAI.png", self.html())
        self.assertIn("m2", self.html())


class TestServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = gui.Handler.log_message
        gui.Handler.log_message = lambda *a: None
        cls.srv = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        gui.Handler.log_message = cls._log

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.getheader("HX-PTag"), resp.read()
        finally:
            conn.close()

    def test_unchanged_cards_are_not_sent_again(self):
        gui.set_envelope(envelope(record("llamaswap", swap_block())))
        status, tag, body = self.get("/fragment/hosts")
        self.assertEqual(status, 200)
        self.assertIn(b"Model a", body)
        self.assertEqual(self.get("/fragment/hosts", {"HX-PTag": tag})[::2], (304, b""))
        gui.set_envelope(envelope(record("llamaswap", swap_block("stopped"))))
        self.assertEqual(self.get("/fragment/hosts", {"HX-PTag": tag})[0], 200)

    def test_a_server_error_does_not_replace_the_cards(self):
        gui.set_envelope(envelope(record("llamaswap", swap_block())))
        config = re.search(r'name="htmx-config" content="([^"]+)"', self.get("/")[2].decode())[1]
        self.assertEqual(json.loads(config.replace("&quot;", '"'))["noSwap"], [204, 304, "4xx", "5xx"])
        with patch.object(gui, "render_cards", side_effect=RuntimeError("boom")):
            self.assertEqual(self.get("/fragment/hosts")[0], 500)
            self.assertIn(b"Cards not updating", self.get("/fragment/checked")[2])
        self.assertEqual(self.get("/fragment/hosts")[0], 200)
        self.assertNotIn(b"Cards not updating", self.get("/fragment/checked")[2])

    def test_page_carries_the_tag_and_needs_nothing_from_the_internet(self):
        _status, _tag, body = self.get("/")
        page = body.decode("utf-8")
        self.assertIn(f'hx-ptag="{self.get("/fragment/hosts")[1]}"', page)
        linked = re.findall(r'(?:src|href)="([^"]+)"', re.sub(r"<!--.*?-->", "", page, flags=re.S))
        self.assertTrue(linked)
        for url in linked:
            self.assertTrue(url.startswith("/"), url)
            self.assertEqual(self.get(url)[0], 200, url)

    def test_vendored_htmx_has_what_the_page_relies_on(self):
        # v1 relied on a ptag extension its htmax.js did not contain.
        self.assertIn("registerExtension('ptag'", (ROOT / "hx-ptag.js").read_text(encoding="utf-8"))
        htmx = (ROOT / "htmax.js").read_text(encoding="utf-8")
        for needed in ("innerMorph", "morphIgnore", "htmx-config"):
            self.assertIn(needed, htmx)

    def test_unknown_paths_are_404(self):
        for path in ("/nope", "/llm-fleet.csv", "/llm-fleet.db", "/images/../llm-fleet.db"):
            self.assertEqual(self.get(path)[0], 404, path)


class TestHostsPage(unittest.TestCase):
    HOST = {"hostname": "studio", "endpoint": "192.0.2.10:11434", "kind": "ollama", "sort": "10", "description": "Main"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "hosts.db"
        probe = gui.import_probe_module(gui.PROBE_PATH)
        for name, value in (("HOSTS_DB", self.db), ("PROBE", probe)):
            p = patch.object(gui, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(gui.Handler, "log_message", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)
        self.srv = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        # A short poll, because every test here stops its own server.
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        gui._list_changed.clear()

    def request(self, method, path, fields=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        try:
            conn.request(method, path, urlencode(fields) if fields is not None else None, headers or {})
            resp = conn.getresponse()
            return resp.status, resp.getheader("Location"), resp.read().decode("utf-8")
        finally:
            conn.close()

    def save(self, headers=None, **changes):
        return self.request("POST", "/hosts/save", {**self.HOST, **changes}, headers)

    def test_add_edit_and_delete(self):
        self.assertIn("The list is empty", self.request("GET", "/hosts")[2])
        self.assertEqual(self.save()[:2], (303, "/hosts"))
        self.assertTrue(gui._list_changed.is_set())
        host = gui.list_hosts(self.db)[0]
        self.assertEqual({k: str(host[k]) for k in self.HOST}, self.HOST)

        page = self.request("GET", f"/hosts?edit={host['id']}")[2]
        self.assertIn("Edit host", page)
        self.assertIn('value="192.0.2.10:11434"', page)
        self.assertEqual(self.save(id=host["id"], hostname="renamed", kind="llama-swap")[0], 303)
        changed = gui.list_hosts(self.db)
        self.assertEqual([(h["id"], h["hostname"], h["kind"]) for h in changed], [(host["id"], "renamed", "llamaswap")])

        self.assertEqual(self.request("POST", "/hosts/delete", {"id": host["id"]})[:2], (303, "/hosts"))
        self.assertEqual(gui.list_hosts(self.db), [])

    def test_bad_entries_are_refused_and_keep_what_was_typed(self):
        for field, value, message in (
                ("endpoint", "http://192.0.2.10:11434", "use host:port only"),
                ("endpoint", "192.0.2.10", "missing port"),
                ("endpoint", "192.0.2.10:99999", "from 1 to 65535"),
                ("hostname", " ", "missing hostname"),
                ("kind", "", "no kind given"),
                ("sort", "first", "bad sort value"),
                ("sort", "9" * 30, "too large")):
            status, _loc, page = self.save(**{"description": "typed text", field: value})
            self.assertEqual(status, 400, value)
            self.assertIn(message, page)
            self.assertIn('value="typed text"', page)
        self.assertEqual(gui.list_hosts(self.db), [])

    def test_one_service_cannot_be_listed_twice(self):
        self.save(endpoint="studio.example:11434")
        status, _loc, page = self.save(endpoint="Studio.example:11434")
        self.assertEqual(status, 400)
        self.assertIn("already in the list as Ollama", page)
        # Another kind on the same port is fine: Ollama also speaks the OpenAI API.
        self.assertEqual(self.save(endpoint="studio.example:11434", kind="openai")[0], 303)

    def test_a_host_that_is_gone_is_reported(self):
        self.assertEqual(self.request("GET", "/hosts?edit=7")[0], 404)
        for host_id in ("7", "x", "9" * 40):
            status, _loc, page = self.save(id=host_id)
            self.assertEqual(status, 400, host_id)
            self.assertIn("no longer in the list", page)

    def test_forms_from_other_sites_are_refused(self):
        here = f"127.0.0.1:{self.srv.server_address[1]}"
        for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site", "Origin": f"http://{here}"}):
            self.assertEqual(self.save(headers)[0], 403, headers)
        self.assertEqual(gui.list_hosts(self.db), [])
        self.assertEqual(self.save({"Origin": f"http://{here}"})[0], 303)

    def test_bad_posts(self):
        self.assertEqual(self.request("POST", "/nope", {})[0], 404)
        self.assertEqual(self.save(description="x" * gui.MAX_FORM_BYTES)[0], 400)
        self.assertEqual(self.request("GET", "/hosts/delete?id=1")[0], 404)

    def test_entries_are_escaped(self):
        evil = "\"><script>alert(1)</script>'"
        self.save(hostname=evil, description=evil)
        host = gui.list_hosts(self.db)[0]
        self.assertNotIn("<script", self.request("GET", f"/hosts?edit={host['id']}")[2])
        self.assertNotIn("<script", self.save(hostname=evil, endpoint=evil)[2])

    def test_a_list_that_cannot_be_written_says_so(self):
        self.save()
        with patch.object(gui, "save_host", side_effect=sqlite3.OperationalError("attempt to write a readonly database")):
            status, _loc, page = self.save(hostname="other")
        self.assertEqual(status, 400)
        self.assertIn("readonly database", page)

    def test_a_changed_list_is_checked_at_once(self):
        swept, stop = threading.Semaphore(0), threading.Event()
        self.addCleanup(stop.set)
        with patch.object(gui, "_probe_once_with", side_effect=lambda *a, **k: swept.release() or envelope()):
            gui.start_probe_thread(gui.PROBE, self.db, stop)
            self.assertTrue(swept.acquire(timeout=2))
            self.save()
            self.assertTrue(swept.acquire(timeout=2), "no new check after the list changed")
            stop.set()

    def test_the_command_line_probe_reads_the_same_list(self):
        self.save(sort="20")
        self.save(sort="10", kind="llama-swap", endpoint="192.0.2.10:7999")
        rows, warnings = gui.PROBE.read_rows(str(self.db))
        self.assertEqual(warnings, [])
        self.assertEqual([(r.sort, r.endpoint, r.provider) for r in rows],
                         [(10, "192.0.2.10:7999", "llamaswap"), (20, "192.0.2.10:11434", "ollama")])

    def test_fixture_has_no_list_to_edit(self):
        with patch.object(gui, "HOSTS_DB", None):
            self.assertIn("no host list to edit", self.request("GET", "/hosts")[2])
            self.assertEqual(self.save()[0], 404)

    def test_probe_and_gui_agree(self):
        self.assertEqual(gui.VERSION, gui.PROBE.__version__)
        self.assertEqual(set(gui.KIND_NAMES), set(gui.PROBE.KINDS))


class TestFixture(unittest.TestCase):
    def test_sample_covers_every_provider_and_renders(self):
        env = json.loads((ROOT / "sample.json").read_text(encoding="utf-8"))
        self.assertEqual(env["schema_version"], 5)
        self.assertEqual({r["provider"] for r in env["results"]}, set(gui.KIND_NAMES))
        self.assertIn('data-state="ready"', gui.render_cards_fragment(env))


class TestPtagNormalization(unittest.TestCase):
    def _base_host(self):
        return {
            "hostname": "h",
            "provider": "ollama",
            "endpoint": "e",
            "reachable": True,
            "latency_ms": 5,
            "ollama": {
                "version": "1.0",
                "loaded": [
                    {
                        "name": "m",
                        "size": 1,
                        "size_vram": 1,
                        "gpu_fraction": 1.0,
                        "ttl_seconds": 65,
                        "expires_at": "soon",
                    }
                ],
                "downloaded": [{"name": "m"}],
            },
        }

    def test_same_minute_bucket_same_tag(self):
        h1 = self._base_host()
        h2 = json.loads(json.dumps(h1))
        h2["ollama"]["loaded"][0]["ttl_seconds"] = 70
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

    def test_different_minute_bucket_different_tag(self):
        h1 = self._base_host()
        h2 = json.loads(json.dumps(h1))
        h2["ollama"]["loaded"][0]["ttl_seconds"] = 130
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertNotEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

    def test_latency_ignored_same_tag(self):
        h1 = self._base_host()
        h2 = json.loads(json.dumps(h1))
        h2["latency_ms"] = 40
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

    def test_forever_same_vs_numeric_different(self):
        h1 = self._base_host()
        h2 = json.loads(json.dumps(h1))
        h1["ollama"]["loaded"][0]["ttl_seconds"] = "forever"
        h2["ollama"]["loaded"][0]["ttl_seconds"] = "forever"
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

        h3 = json.loads(json.dumps(h1))
        h3["ollama"]["loaded"][0]["ttl_seconds"] = 60
        self.assertNotEqual(gui.envelope_ptag(env1), gui.envelope_ptag({"results": [h3]}))

    def test_loaded_appearance_changes_tag(self):
        h1 = self._base_host()
        h2 = json.loads(json.dumps(h1))
        # Remove the loaded model entirely
        h2["ollama"]["loaded"] = []
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertNotEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))

    def test_ptag_does_not_mutate_input(self):
        h1 = self._base_host()
        env = {"results": [h1]}
        before = json.loads(json.dumps(env))
        _ = gui.envelope_ptag(env)
        self.assertEqual(before, env)

    def test_installed_flag_changes_tag(self):
        # Two envelopes identical except one voice's installed flips -> tags differ
        h1 = {
            "hostname": "h",
            "provider": "piper",
            "endpoint": "e",
            "reachable": True,
            "piper": {"program": "p", "version": "1", "voices": [{"name": "v1", "languages": ["en"], "installed": True}]},
        }
        h2 = json.loads(json.dumps(h1))
        h2["piper"]["voices"][0]["installed"] = False
        env1 = {"results": [h1]}
        env2 = {"results": [h2]}
        self.assertNotEqual(gui.envelope_ptag(env1), gui.envelope_ptag(env2))


if __name__ == "__main__":
    unittest.main()