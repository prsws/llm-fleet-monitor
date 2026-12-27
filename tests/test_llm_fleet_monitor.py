# tests/test_llm_fleet_monitor.py
from __future__ import annotations

import csv
import errno
import importlib.util
import io
import json
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "llm-fleet-monitor.py"


def load_monitor_module():
    spec = importlib.util.spec_from_file_location("llm_fleet_monitor", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None
    assert spec.loader is not None

    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


monitor = load_monitor_module()


class TestLlmFleetMonitorUtilities(unittest.TestCase):
    def test_parse_bool_accepts_common_truthy_and_falsey_values(self):
        self.assertTrue(monitor.parse_bool("true"))
        self.assertTrue(monitor.parse_bool("YES"))
        self.assertTrue(monitor.parse_bool("1"))

        self.assertFalse(monitor.parse_bool("false"))
        self.assertFalse(monitor.parse_bool("0"))
        self.assertFalse(monitor.parse_bool(""))
        self.assertFalse(monitor.parse_bool("not-a-bool"))

    def test_human_size(self):
        self.assertEqual(monitor.human_size(None), "?")
        self.assertEqual(monitor.human_size(999), "999 B")
        self.assertEqual(monitor.human_size(1_500_000), "1.5 MB")
        self.assertEqual(monitor.human_size(2_000_000_000), "2.0 GB")

    def test_human_ttl(self):
        self.assertEqual(monitor.human_ttl("forever"), "forever")
        self.assertEqual(monitor.human_ttl(5), "5s")
        self.assertEqual(monitor.human_ttl(65), "1m05s")
        self.assertEqual(monitor.human_ttl(3661), "1h01m01s")
        self.assertEqual(monitor.human_ttl("bad"), "?")

    def test_parse_host_port(self):
        self.assertEqual(monitor.parse_host_port("localhost:11434"), ("localhost", 11434))

        with self.assertRaises(ValueError):
            monitor.parse_host_port("localhost")
        for bad in ("http://192.0.2.1:80", "192.0.2.1/x:80", ":80", "a b:80", "h:0", "h:65536", "h:", "h:-1", "h:8_0"):
            with self.assertRaises(ValueError, msg=bad):
                monitor.parse_host_port(bad)


class TestLlmFleetMonitorCsv(unittest.TestCase):
    def write_csv(self, rows, fieldnames=None):
        fieldnames = fieldnames or ["sort", "hostname", "description", "endpoint", "ollama", "whisper", "piper", "openai"]
        tmp = tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8", delete=False)
        with tmp:
            writer = csv.DictWriter(tmp, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        return tmp.name

    def test_read_rows_accepts_valid_single_provider_rows(self):
        path = self.write_csv(
            [
                {
                    "sort": "10",
                    "hostname": "host1",
                    "description": "Ollama host",
                    "endpoint": "127.0.0.1:11434",
                    "ollama": "true",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "false",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)

        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].hostname, "host1")
        self.assertEqual(rows[0].provider, "ollama")
        self.assertEqual(rows[0].sort, 10)

    def test_read_rows_skips_rows_with_multiple_provider_flags(self):
        path = self.write_csv(
            [
                {
                    "sort": "10",
                    "hostname": "bad",
                    "description": "Invalid",
                    "endpoint": "127.0.0.1:1234",
                    "ollama": "true",
                    "whisper": "true",
                    "piper": "false",
                    "openai": "false",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)

        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("expected exactly one provider flag", warnings[0])

    def test_read_rows_skips_bad_endpoint(self):
        path = self.write_csv(
            [
                {
                    "sort": "10",
                    "hostname": "bad",
                    "description": "Invalid",
                    "endpoint": "127.0.0.1",
                    "ollama": "true",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "false",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)

        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("bad endpoint", warnings[0])

    def test_read_rows_parses_sort_field(self):
        path = self.write_csv(
            [
                {
                    "sort": "42",
                    "hostname": "ok",
                    "description": "Has sort",
                    "endpoint": "127.0.0.1:11434",
                    "ollama": "true",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "false",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)
        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].sort, 42)

    def test_read_rows_skips_row_with_non_integer_sort(self):
        path = self.write_csv(
            [
                {
                    "sort": "banana",
                    "hostname": "bad",
                    "description": "Invalid sort",
                    "endpoint": "127.0.0.1:11434",
                    "ollama": "true",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "false",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)
        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("bad sort value", warnings[0])

    def test_read_rows_rejects_missing_sort_column(self):
        # old header without sort
        path = self.write_csv(
            [
                {
                    "hostname": "ok",
                    "description": "Missing sort column",
                    "endpoint": "127.0.0.1:11434",
                    "ollama": "true",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "false",
                }
            ],
            fieldnames=["hostname", "description", "endpoint", "ollama", "whisper", "piper", "openai"],
        )

        with self.assertRaises(ValueError) as cm:
            monitor.read_rows(path)
        self.assertIn("sort", str(cm.exception))

    def test_read_rows_accepts_openai_provider(self):
        path = self.write_csv(
            [
                {
                    "sort": "10",
                    "hostname": "openai-host",
                    "description": "OpenAI-compatible endpoint",
                    "endpoint": "127.0.0.1:8000",
                    "ollama": "false",
                    "whisper": "false",
                    "piper": "false",
                    "openai": "true",
                }
            ]
        )

        rows, warnings = monitor.read_rows(path)

        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].hostname, "openai-host")
        self.assertEqual(rows[0].provider, "openai")

    def test_read_rows_rejects_missing_openai_column(self):
        # CSV without openai column should fail at startup
        path = self.write_csv(
            [
                {
                    "sort": "10",
                    "hostname": "ok",
                    "description": "Missing openai column",
                    "endpoint": "127.0.0.1:11434",
                    "ollama": "false",
                    "whisper": "false",
                    "piper": "true",
                }
            ],
            fieldnames=["sort", "hostname", "description", "endpoint", "ollama", "whisper", "piper"],
        )

        with self.assertRaises(ValueError) as cm:
            monitor.read_rows(path)
        self.assertIn("openai", str(cm.exception))


class TestLlmFleetMonitorRendering(unittest.TestCase):
    def test_render_text_for_unreachable_host(self):
        envelope = {
            "schema_version": 5,
            "probed_at": "now",
            "results": [
                {
                    "sort": 10,
                    "hostname": "host1",
                    "description": "Test host",
                    "endpoint": "127.0.0.1:11434",
                    "provider": "ollama",
                    "reachable": False,
                    "latency_ms": None,
                    "error": {"kind": "timeout", "detail": "timed out"},
                    "ollama": None,
                    "whisper": None,
                    "piper": None,
                    "openai": None,
                }
            ],
        }

        text = monitor.render_text(envelope)

        self.assertIn("host1 — Test host", text)
        self.assertIn("reachable  NO — timeout — timed out", text)

    def test_probe_fleet_uses_read_rows_and_run_probe(self):
        fake_rows = [monitor.Row(10, "h", "d", "127.0.0.1:1", "ollama")]
        fake_envelope = {"schema_version": 5, "probed_at": "x", "results": []}

        with patch.object(monitor, "read_rows", return_value=(fake_rows, [])) as read_rows:
            with patch.object(monitor, "run_probe", return_value=fake_envelope) as run_probe:
                result = monitor.probe_fleet("fleet.csv", timeout=1.5, max_workers=2)

        self.assertEqual(result, fake_envelope)
        read_rows.assert_called_once_with("fleet.csv")
        run_probe.assert_called_once_with(fake_rows, timeout=1.5, max_workers=2)


class TestLlmFleetMonitorSorting(unittest.TestCase):
    def test_run_probe_sorts_results_by_sort_field(self):
        rows = [
            monitor.Row(30, "c", "d3", "127.0.0.1:3", "ollama"),
            monitor.Row(10, "a", "d1", "127.0.0.1:1", "ollama"),
            monitor.Row(20, "b", "d2", "127.0.0.1:2", "ollama"),
        ]

        def fake_build_record(row, timeout):
            return {"sort": row.sort, "hostname": row.hostname}

        with patch.object(monitor, "build_record", side_effect=fake_build_record):
            env = monitor.run_probe(rows, timeout=1.0)

        self.assertEqual([r["sort"] for r in env["results"]], [10, 20, 30])

    def test_run_probe_breaks_sort_ties_by_endpoint(self):
        # Hostnames deliberately sort the OPPOSITE way from endpoints
        # ("a-host" before "z-host" alphabetically, but its endpoint
        # 127.0.0.1:2 is lexically greater than 127.0.0.1:1). If the
        # tiebreak ever regresses to hostname, this assertion order flips
        # and the test fails.
        rows = [
            monitor.Row(10, "a-host", "d", "127.0.0.1:2", "ollama"),
            monitor.Row(10, "z-host", "d", "127.0.0.1:1", "ollama"),
        ]

        def fake_build_record(row, timeout):
            return {"sort": row.sort, "hostname": row.hostname, "endpoint": row.endpoint}

        with patch.object(monitor, "build_record", side_effect=fake_build_record):
            env = monitor.run_probe(rows, timeout=1.0)

        self.assertEqual(
            [r["endpoint"] for r in env["results"]], ["127.0.0.1:1", "127.0.0.1:2"]
        )
        self.assertEqual([r["hostname"] for r in env["results"]], ["z-host", "a-host"])

    def test_run_probe_schema_version_is_5(self):
        rows = [monitor.Row(10, "a", "d", "127.0.0.1:1", "ollama")]

        def fake_build_record(row, timeout):
            return {"sort": row.sort, "hostname": row.hostname}

        with patch.object(monitor, "build_record", side_effect=fake_build_record):
            env = monitor.run_probe(rows, timeout=1.0)

        self.assertEqual(env["schema_version"], 5)


class TestKindColumn(unittest.TestCase):
    def read(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hosts.csv"
            path.write_text(text, encoding="utf-8")
            return monitor.read_rows(str(path))

    def test_every_kind_is_accepted_in_any_spelling(self):
        kinds = ["ollama", "openai", "rapid-mlx", "llama-swap", "Whisper", "PIPER", "rapidmlx", "llama_swap"]
        rows, warnings = self.read("sort,hostname,description,endpoint,kind\n" + "".join(
            f"{i},h,d,127.0.0.1:{i + 1},{k}\n" for i, k in enumerate(kinds)))
        self.assertEqual(warnings, [])
        self.assertEqual([r.provider for r in rows], [
            "ollama", "openai", "rapidmlx", "llamaswap", "whisper", "piper", "rapidmlx", "llamaswap"])

    def test_unknown_and_blank_kinds_are_skipped_with_a_warning(self):
        rows, warnings = self.read(
            "sort,hostname,description,endpoint,kind\n1,a,d,127.0.0.1:1,olama\n2,b,d,127.0.0.1:2,\n")
        self.assertEqual(rows, [])
        self.assertIn("unknown kind 'olama'", warnings[0])
        self.assertIn("no kind given", warnings[1])

    def test_old_nine_column_list_still_works(self):
        rows, warnings = self.read(
            "sort,hostname,description,endpoint,ollama,whisper,piper,openai,rapidmlx\n"
            "1,a,d,127.0.0.1:1,false,false,false,false,true\n")
        self.assertEqual(warnings, [])
        self.assertEqual(rows[0].provider, "rapidmlx")

    def test_list_without_kind_or_flags_names_the_kind_column(self):
        with self.assertRaisesRegex(ValueError, "kind"):
            self.read("sort,hostname,description,endpoint\n1,a,d,127.0.0.1:1\n")

    def test_shipped_example_list_is_valid_and_uses_dummy_addresses(self):
        rows, warnings = monitor.read_rows(str(ROOT / "example.llm-fleet.csv"))
        self.assertEqual(warnings, [])
        self.assertEqual({r.provider for r in rows}, set(monitor.KINDS))
        # 192.0.2.0/24 is reserved for documentation (RFC 5737).
        self.assertTrue(all(r.endpoint.startswith("192.0.2.") for r in rows))


class FakeServer:
    """Stands in for _open(): canned bodies by path, and a log of every request."""

    def __init__(self, bodies):
        self.bodies = bodies
        self.calls = []

    def __call__(self, host, port, path, timeout, *, query=None, accept="application/json"):
        self.calls.append((path, dict(query or {})))
        body = self.bodies.get(path)
        if callable(body):
            body = body(query or {})
        if body is None:
            raise monitor.HTTPError(f"http://{host}:{port}{path}", 404, "Not Found", {}, None)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        resp = io.BytesIO(raw)
        resp.status = 200
        resp.headers = {}
        return resp

    def paths(self):
        return [p for p, _q in self.calls]


def sse(*events):
    return b"".join(
        b"event:message\ndata:" + json.dumps({"type": t, "data": json.dumps(d)}).encode() + b"\n\n" for t, d in events)


def swap_model(model_id, status="unloaded"):
    return {"id": model_id, "name": model_id.upper(), "context_length": 64000,
            "status": {"value": status}, "meta": {"llamaswap": {"type": "model"}}}


class TestAllowedPaths(unittest.TestCase):
    def test_paths_that_change_server_state_are_refused_before_any_request(self):
        for path in ("/unload", "/upstream/m/", "/api/models/unload", "/v1/cache/clear",
                     "/v1/cache/import", "/v1/requests/1/cancel", "/v1/chat/completions"):
            with self.subTest(path=path), patch.object(monitor, "urlopen") as urlopen:
                with self.assertRaises(ValueError):
                    monitor._open("127.0.0.1", 1, path, 1.0)
                urlopen.assert_not_called()

    def serve(self, location):
        seen = []

        class Redirecting(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.path)
                self.send_response(302 if self.path == "/v1/models" else 200)
                if self.path == "/v1/models":
                    self.send_header("Location", location)
                self.end_headers()
                if self.path != "/v1/models":
                    self.wfile.write(b'{"data": []}')

        srv = HTTPServer(("127.0.0.1", 0), Redirecting)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv.server_address[1], seen

    def test_a_redirect_cannot_lead_to_another_path(self):
        for location in ("/unload", "/upstream/m/", "/v1/models/../../unload"):
            with self.subTest(location=location):
                port, seen = self.serve(location)
                ok, _latency, _data, err = monitor.probe_openai("127.0.0.1", port, 2.0)
                self.assertEqual((ok, err["kind"], seen), (False, "protocol", ["/v1/models"]))

    def test_a_redirect_to_an_allowed_path_is_followed(self):
        port, seen = self.serve("/v1/status")
        self.assertTrue(monitor.probe_openai("127.0.0.1", port, 2.0)[0])
        self.assertEqual(seen, ["/v1/models", "/v1/status"])

    def test_urlopen_is_called_in_one_place_only(self):
        # A second call site would bypass the allow-list.
        self.assertEqual(MODULE_PATH.read_text(encoding="utf-8").count("urlopen("), 1)


class TestProbeLlamaSwap(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.last_id = 7
        self.states = [{"id": "a", "state": "ready", "readySince": "2026-01-01T00:00:00Z"}, {"id": "b", "state": "stopped"}]
        self.in_flight = {"operation": "snapshot"}      # llama-swap omits an empty list
        self.server = FakeServer({
            "/v1/models": {"data": [
                swap_model("a", "loaded"), swap_model("b"), swap_model("c"),
                {"id": "large", "name": "LARGE slot", "meta": {"llamaswap": {
                    "type": "selector", "strategy": "warm", "targets": ["a", "b"]}}},
                {"id": "small", "meta": {"llamaswap": {"type": "selector", "targets": ["c"]}}},
            ]},
            "/api/events": lambda q: sse(("modelStatus", self.states), ("uiConfig", {}), ("inflight", self.in_flight)),
            "/api/version": {"version": "v266"},
            "/metrics": b"# HELP x\nllamaswap_memory_used_bytes 32\nllamaswap_memory_total_bytes 64\n",
            "/api/metrics/activity": self.activity,
        })

    def activity(self, query):
        def row(i, model, tps, code=200):
            return {"id": i, "timestamp": self.now.isoformat(), "model": model, "resp_status_code": code,
                    "tokens": {"tokens_per_second": tps}}
        if "model" in query:
            return {"data": [], "total_pages": 0}
        rows = [row(self.last_id, "a", 90.0), row(2, "a", -1), row(1, "a", 80.0, 500)]
        return {"data": rows[:query["limit"]], "total_pages": 1}

    def probe(self, previous=None):
        with patch.object(monitor, "_open", self.server):
            return monitor.probe_llamaswap("h", 1, 1.0, previous)

    def test_models_and_slots_are_separated(self):
        ok, _latency, d, err = self.probe()
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual([m["id"] for m in d["models"]], ["a", "b", "c"])
        self.assertEqual([(s["id"], s["model"]) for s in d["slots"]], [("large", "a"), ("small", None)])
        self.assertEqual((d["version"], d["in_flight"], d["memory"]), ("v266", 0, {"used_bytes": 32, "total_bytes": 64}))

    def test_during_a_swap_the_incoming_model_fills_the_slot(self):
        self.states = [{"id": "a", "state": "stopping"}, {"id": "b", "state": "starting", "loadingProgress": 0.4}]
        slot = self.probe()[2]["slots"][0]
        self.assertEqual((slot["model"], slot["replacing"]), ("b", "a"))

    def test_replacing_means_a_swap_not_just_any_model_unloading(self):
        self.states = [{"id": "a", "state": "ready"}, {"id": "b", "state": "stopping"}]
        slot = self.probe()[2]["slots"][0]
        self.assertEqual((slot["model"], slot["replacing"]), ("a", None))

    def test_two_models_up_in_one_slot_are_both_reported(self):
        self.states = [{"id": "a", "state": "ready"}, {"id": "b", "state": "ready"}]
        d = self.probe()[2]
        text = "\n".join(monitor.render_llamaswap({"llamaswap": d}, False))
        self.assertIn("large      a  ready", text)
        self.assertIn("also up    b  ready", text)

    def test_slot_targets_named_by_alias_find_their_model(self):
        listed = self.server.bodies["/v1/models"]["data"]
        listed[3]["meta"]["llamaswap"]["targets"] = ["nick", "a", "other"]
        listed[0]["meta"]["llamaswap"]["aliases"] = ["nick"]
        self.states[1].update(state="stopped", aliases=["other"])
        slot = self.probe()[2]["slots"][0]
        self.assertEqual((slot["targets"], slot["model"]), (["a", "b"], "a"))

    def test_aliases_peers_and_profiles_are_not_counted_as_models(self):
        self.server.bodies["/v1/models"]["data"] += [
            {"id": "nick", "meta": {"llamaswap": {"type": "alias", "modelID": "a"}}},
            {"id": "far/m", "meta": {"llamaswap": {"type": "peer", "peerID": "far"}}},
            {"id": "pin", "meta": {"llamaswap": {"type": "profile"}}}]
        self.assertEqual([m["id"] for m in self.probe()[2]["models"]], ["a", "b", "c"])

    def test_unlisted_models_appear_while_they_use_memory(self):
        self.states += [{"id": "hidden", "name": "Hidden", "state": "ready", "unlisted": True},
                        {"id": "resting", "state": "stopped", "unlisted": True}]
        models = self.probe()[2]["models"]
        self.assertEqual([(m["id"], m["state"]) for m in models[3:]], [("hidden", "ready")])

    def test_hours_that_were_not_read_are_unknown_not_zero(self):
        total = 12000

        def busy(query):
            if "model" in query:
                return {"data": [], "total_pages": 0}
            limit, page = query["limit"], query.get("page", 1)
            ids = range(total - (page - 1) * limit, max(0, total - page * limit), -1)
            return {"total_pages": -(-total // limit), "data": [
                {"id": i, "model": "a", "resp_status_code": 200,
                 "timestamp": (self.now - timedelta(seconds=7 * (total - i))).isoformat()} for i in ids]}

        self.server.bodies["/api/metrics/activity"] = busy
        first = self.probe()[2]
        counts = [h["requests"] for h in first["activity"]["hours"]]
        known = [n for n in counts if n is not None]
        self.assertTrue(first["activity"]["truncated"])
        self.assertEqual(sum(known), 5 * 999)
        self.assertNotIn(0, counts)
        self.assertEqual(counts, [None] * (24 - len(known)) + known)
        self.assertEqual(self.probe(first)[2]["activity"]["hours"], first["activity"]["hours"])
        self.assertIn("at least 4995", "\n".join(monitor.render_llamaswap({"llamaswap": first}, False)))

    def test_only_the_number_of_in_flight_requests_is_kept(self):
        self.in_flight = {"operation": "snapshot", "requests": [{"req_headers": {"Authorization": "SECRET"}, "remote_ip": "1.2.3.4"}]}
        d = self.probe()[2]
        self.assertEqual(d["in_flight"], 1)
        self.assertNotIn("SECRET", json.dumps(d))
        self.assertNotIn("1.2.3.4", json.dumps(d))

    def test_activity_counts_errors_and_ignores_unreported_speeds(self):
        a = self.probe()[2]["activity"]
        self.assertEqual(len(a["hours"]), 24)
        self.assertEqual((sum(h["requests"] for h in a["hours"]), sum(h["errors"] for h in a["hours"])), (3, 1))
        self.assertEqual(a["by_model"]["a"]["tokens_per_second"], 90.0)

    def test_history_is_reread_only_when_a_new_request_arrived(self):
        first = self.probe()[2]
        self.server.calls.clear()
        second = self.probe(first)[2]
        history = [q for p, q in self.server.calls if p == "/api/metrics/activity"]
        self.assertEqual(history, [{"limit": 1}])
        self.assertEqual(second["activity"], first["activity"])
        self.last_id = 8
        self.server.calls.clear()
        self.probe(second)
        self.assertEqual(len([1 for p, _q in self.server.calls if p == "/api/metrics/activity"]), 2)

    def test_extras_missing_still_gives_a_card(self):
        # Another llama-swap version may lack every route but the model list.
        self.server.bodies = {"/v1/models": self.server.bodies["/v1/models"]}
        ok, _latency, d, _err = self.probe()
        self.assertTrue(ok)
        self.assertEqual(d["slots"][0]["model"], "a")       # from status.value
        self.assertEqual([d[k] for k in ("version", "memory", "activity", "in_flight")], [None] * 4)

    def test_running_is_the_fallback_for_model_states(self):
        del self.server.bodies["/api/events"]
        self.server.bodies["/running"] = {"running": [{"model": "b", "state": "ready", "cmd": "x --api-key SECRET"}]}
        d = self.probe()[2]
        self.assertEqual(d["slots"][0]["model"], "b")
        self.assertNotIn("SECRET", json.dumps(d))

    def test_unreachable(self):
        with patch.object(monitor, "_open", side_effect=ConnectionRefusedError("x")):
            ok, _latency, data, err = monitor.probe_llamaswap("h", 1, 1.0)
        self.assertEqual((ok, data, err["kind"]), (False, None, "refused"))

    def test_text_report(self):
        rec = {"provider": "llamaswap", "reachable": True, "latency_ms": 1, "endpoint": "h:1", "llamaswap": self.probe()[2]}
        text = monitor.render_text({"results": [rec]}, verbose=True)
        self.assertIn("large      a  ready  90 tok/s", text)
        self.assertIn("small      empty", text)
        self.assertIn("3 configured", text)


class TestProbeRapidMlx(unittest.TestCase):
    STATUS = {"status": "idle", "total_requests_processed": 5, "uptime_s": 10,
              "cache": {"hits": 9, "misses": 1, "hit_rate": 0.9, "evictions": 325, "entry_count": 8, "memory_utilization": 0.52}}

    def probe(self, models, status=None, health=b'{"status":"healthy","ready":true}'):
        server = FakeServer({"/v1/models": {"data": models}, "/v1/status": status or self.STATUS, "/health": health})
        with patch.object(monitor, "_open", server):
            return monitor.probe_rapidmlx("h", 1, 1.0)[2]

    def test_one_model_under_two_names_is_counted_once(self):
        d = self.probe([
            {"id": "mlx-community/Qwen3.5-4B-MLX-4bit", "speculative_decoding": {"x": 1}},
            {"id": "qwen3.5-4b-4bit"},
            {"id": "mlx-community/embeddinggemma-2-bf16", "embedding_dimensions": 768}])
        self.assertEqual(d["model_count"], 2)
        self.assertEqual(d["models"][0]["aliases"], ["qwen3.5-4b-4bit"])
        self.assertTrue(d["models"][0]["supports_spec_decode"])
        self.assertTrue(d["models"][1]["is_embedding"])
        self.assertEqual(d["health"], "healthy")

    def test_health_says_what_keeps_the_server_from_being_ready(self):
        # rapid-mlx's own `status` is "healthy" even while it loads.
        for body, expected in (
                (b'{"status":"healthy","ready":true,"state":"ready"}', "healthy"),
                (b'{"status":"healthy","ready":false,"state":"loading"}', "loading"),
                (b'{"status":"healthy","ready":false}', "not ready"),
                (b'{"status":"healthy"}', "healthy"),       # older builds
                (b"OK", "OK"), (b"[]", None)):
            with self.subTest(body=body):
                self.assertEqual(self.probe([{"id": "m"}], health=body)["health"], expected)

    def test_lifetime_evictions_are_not_an_alarm_but_a_full_cache_is(self):
        def text(status):
            rec = {"rapidmlx": self.probe([{"id": "m"}], status)}
            return "\n".join(monitor.render_rapidmlx(rec, False))
        self.assertNotIn("NEARLY FULL", text(self.STATUS))
        self.assertNotIn("THRASHING", text(self.STATUS))
        full = dict(self.STATUS, cache=dict(self.STATUS["cache"], memory_utilization=0.9))
        self.assertIn("NEARLY FULL", text(full))


class TestClassifyError(unittest.TestCase):
    def test_no_route_to_host(self):
        exc = OSError(errno.EHOSTUNREACH, "No route to host")
        self.assertEqual(monitor.classify_error(exc)[0], "no-route")
        self.assertEqual(monitor.classify_error(monitor.URLError(exc))[0], "no-route")

    # Regression coverage for the refused-vs-protocol misclassification fix:
    # probe_wyoming() used to re-classify anything isinstance(e, ConnectionError)
    # as "protocol", which silently swallowed classify_error()'s correct
    # ConnectionRefusedError -> "refused" result (ConnectionRefusedError is a
    # ConnectionError subclass). The override is gone now; classify_error()
    # is the sole source of truth. These pin its behavior directly.

    def test_connection_refused_is_refused(self):
        kind, _ = monitor.classify_error(ConnectionRefusedError("refused"))
        self.assertEqual(kind, "refused")

    def test_bare_connection_error_is_protocol(self):
        # This is what wyoming_describe() raises when the socket closes
        # before a full describe/info message arrives (see
        # "closed before info" / "closed mid-event" in wyoming_describe).
        kind, _ = monitor.classify_error(ConnectionError("closed before info"))
        self.assertEqual(kind, "protocol")

    def test_connection_reset_is_protocol(self):
        # ConnectionResetError/BrokenPipeError/ConnectionAbortedError are
        # ConnectionError subclasses that aren't ConnectionRefusedError.
        # Previously unclassified ("other"); now fall in with the bare
        # ConnectionError case above as a side effect of the fix.
        kind, _ = monitor.classify_error(ConnectionResetError("reset"))
        self.assertEqual(kind, "protocol")

    def test_timeout_and_dns_unaffected(self):
        self.assertEqual(monitor.classify_error(socket.timeout("timed out"))[0], "timeout")
        self.assertEqual(monitor.classify_error(socket.gaierror("no such host"))[0], "dns")


class TestProbeWyoming(unittest.TestCase):
    # probe_wyoming() itself, not just classify_error() — proves the local
    # override is actually gone and errors pass through unmodified.

    def test_connection_refused_reports_refused(self):
        with patch.object(monitor, "wyoming_describe", side_effect=ConnectionRefusedError("refused")):
            ok, latency, data, err = monitor.probe_wyoming("127.0.0.1", 10300, 1.0, "whisper")

        self.assertFalse(ok)
        self.assertIsNone(latency)
        self.assertIsNone(data)
        self.assertEqual(err["kind"], "refused")

    def test_dropped_handshake_reports_protocol(self):
        with patch.object(monitor, "wyoming_describe", side_effect=ConnectionError("closed before info")):
            ok, latency, data, err = monitor.probe_wyoming("127.0.0.1", 10300, 1.0, "whisper")

        self.assertFalse(ok)
        self.assertEqual(err["kind"], "protocol")

    def test_no_local_override_delegates_entirely_to_classify_error(self):
        # The bug itself, reproduced directly: before the fix, every one of
        # these except timeout/dns collapsed to "protocol" regardless of
        # what classify_error() actually said.
        cases = [
            (ConnectionRefusedError("x"), "refused"),
            (socket.timeout("x"), "timeout"),
            (socket.gaierror("x"), "dns"),
            (ConnectionError("x"), "protocol"),
        ]
        for exc, expected_kind in cases:
            with self.subTest(exc=type(exc).__name__):
                with patch.object(monitor, "wyoming_describe", side_effect=exc):
                    ok, _latency, _data, err = monitor.probe_wyoming("127.0.0.1", 10300, 1.0, "piper")
                self.assertFalse(ok)
                self.assertEqual(err["kind"], expected_kind)


if __name__ == "__main__":
    unittest.main()