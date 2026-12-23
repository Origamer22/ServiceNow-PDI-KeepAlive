"""
Unit tests for ServiceNow-PDI-KeepAlive (keep_alive.py and workflow YAML).

Zero external dependencies: runs cleanly with
    python3 -m unittest discover -s tests -v
"""
import os
import re
import unittest
from datetime import datetime, timezone

import keep_alive as ka

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKFLOW_PATH = os.path.join(ROOT, ".github", "workflows", "keep_alive.yml")


class FakeClient:
    """In-memory ServiceNow REST client stand-in."""

    def __init__(self, config, routes):
        self.config = config
        self.routes = routes
        self.calls = []

    def request(self, method, path, params=None, payload=None, retries=None):
        self.calls.append((method, path, params, payload))
        key = (method.upper(), path)
        if key in self.routes:
            handler = self.routes[key]
            return handler(params, payload) if callable(handler) else handler
        return ka.HttpResult(status=200, content_type="application/json", latency_ms=12.0, body_text='{"result":[]}', json_data={"result": []})


class TestNormalizationAndConfig(unittest.TestCase):
    def test_normalize_instance_variants(self):
        cases = [
            ("dev12345", ("https://dev12345.service-now.com", "dev12345")),
            ("dev12345.service-now.com", ("https://dev12345.service-now.com", "dev12345")),
            ("https://dev12345.service-now.com/", ("https://dev12345.service-now.com", "dev12345")),
            ("  https://dev99999.service-now.com  ", ("https://dev99999.service-now.com", "dev99999")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(ka.normalize_instance(raw), expected)

    def test_load_config_accepts_sn_instance_or_url(self):
        for key in ("SN_INSTANCE_URL", "SN_INSTANCE", "SNOW_INSTANCE"):
            with self.subTest(key=key):
                cfg = ka.load_config({key: "dev54321", "SN_USERNAME": "admin", "SN_PASSWORD": "secret"})
                self.assertEqual(cfg.base_url, "https://dev54321.service-now.com")
                self.assertEqual(cfg.instance_name, "dev54321")
                self.assertEqual(cfg.mode, "pulse")

    def test_load_config_raises_clear_error_when_missing(self):
        with self.assertRaises(ValueError) as ctx:
            ka.load_config({})
        self.assertIn("SN_INSTANCE_URL", str(ctx.exception))
        self.assertIn("SN_USERNAME", str(ctx.exception))
        self.assertIn("SN_PASSWORD", str(ctx.exception))


class TestShabbatWindow(unittest.TestCase):
    def test_shabbat_window_boundaries_winter_and_summer(self):
        # Winter (IST = UTC+2): Fri 2026-12-18 11:00 UTC == 13:00 IST (Shabbat starts)
        fri_before_winter = ka.get_israel_now(datetime(2026, 12, 18, 10, 59, tzinfo=timezone.utc))
        fri_start_winter = ka.get_israel_now(datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc))
        sat_end_winter = ka.get_israel_now(datetime(2026, 12, 19, 19, 0, tzinfo=timezone.utc))  # 21:00 IST
        self.assertFalse(ka.is_shabbat_window(fri_before_winter))
        self.assertTrue(ka.is_shabbat_window(fri_start_winter))
        self.assertFalse(ka.is_shabbat_window(sat_end_winter))

        # Summer (IDT = UTC+3): Fri 2026-07-10 10:00 UTC == 13:00 IDT (Shabbat starts)
        fri_before_summer = ka.get_israel_now(datetime(2026, 7, 10, 9, 59, tzinfo=timezone.utc))
        fri_start_summer = ka.get_israel_now(datetime(2026, 7, 10, 10, 0, tzinfo=timezone.utc))
        sat_end_summer = ka.get_israel_now(datetime(2026, 7, 11, 18, 0, tzinfo=timezone.utc))  # 21:00 IDT
        self.assertFalse(ka.is_shabbat_window(fri_before_summer))
        self.assertTrue(ka.is_shabbat_window(fri_start_summer))
        self.assertFalse(ka.is_shabbat_window(sat_end_summer))

    def test_schedule_skips_during_shabbat_but_manual_runs(self):
        shabbat_utc = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)  # Fri 17:00 IST
        cfg_sched = ka.Config("https://dev1.service-now.com", "dev1", "admin", "pw", event_name="schedule")
        report = ka.run_keepalive(cfg_sched, client=FakeClient(cfg_sched, {}), now_utc=shabbat_utc)
        self.assertEqual(report.status, "skipped_shabbat")

        cfg_manual = ka.Config("https://dev1.service-now.com", "dev1", "admin", "pw", event_name="workflow_dispatch")
        report_manual = ka.run_keepalive(cfg_manual, client=FakeClient(cfg_manual, {}), now_utc=shabbat_utc)
        self.assertEqual(report_manual.status, "awake")


class TestHealthAndDiagnostics(unittest.TestCase):
    def _config(self, mode="pulse"):
        return ka.Config("https://dev12345.service-now.com", "dev12345", "admin", "pw", mode=mode, event_name="workflow_dispatch")

    def test_awake_pulse_writes_heartbeat_and_formats_summary(self):
        cfg = self._config(mode="pulse")
        routes = {
            ("GET", "/api/now/table/sys_user"): ka.HttpResult(
                200, "application/json", 45.0, '{"result":[{"sys_id":"u1"}]}', {"result": [{"sys_id": "u1"}]}
            ),
            ("GET", "/api/now/table/sys_properties"): ka.HttpResult(
                200, "application/json", 30.0,
                '{"result":[{"name":"glide.buildname","value":"Zurich"}]}',
                {"result": [{"name": "glide.buildname", "value": "Zurich"}]},
            ),
            ("GET", "/api/now/stats/incident"): ka.HttpResult(
                200, "application/json", 20.0,
                '{"result":{"stats":{"count":"12"}}}',
                {"result": {"stats": {"count": "12"}}},
            ),
            ("GET", "/api/now/table/sys_user_preference"): ka.HttpResult(
                200, "application/json", 18.0, '{"result":[]}', {"result": []}
            ),
            ("POST", "/api/now/table/sys_user_preference"): ka.HttpResult(
                201, "application/json", 25.0, '{"result":{"sys_id":"p1"}}', {"result": {"sys_id": "p1"}}
            ),
        }
        client = FakeClient(cfg, routes)
        report = ka.run_keepalive(cfg, client=client, now_utc=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(report.status, "awake")
        self.assertEqual(report.release_build, "Zurich")
        self.assertTrue(report.heartbeat_written)
        self.assertEqual(len(report.probes), len(ka.HEALTH_PROBE_TABLES))
        summary = ka.format_markdown_summary(report)
        self.assertIn("dev12345", summary)
        self.assertIn("Zurich", summary)
        self.assertIn("Active Incidents", summary)
        self.assertIn("`12`", summary)

    def test_detects_hibernating_html_on_http_200(self):
        cfg = self._config()
        html = "<html><body><h1>Your instance is hibernating</h1></body></html>"
        routes = {
            ("GET", "/api/now/table/sys_user"): ka.HttpResult(200, "text/html", 120.0, html, None),
        }
        report = ka.run_keepalive(cfg, client=FakeClient(cfg, routes), now_utc=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(report.status, "hibernating")
        self.assertIn("developer.servicenow.com", report.hint)

    def test_detects_401_unauthorized(self):
        cfg = self._config()
        routes = {
            ("GET", "/api/now/table/sys_user"): ka.HttpResult(401, "application/json", 50.0, '{"error":{"message":"User Not Authenticated"}}', None),
        }
        report = ka.run_keepalive(cfg, client=FakeClient(cfg, routes), now_utc=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(report.status, "auth_error")
        self.assertEqual(report.http_code, 401)


class TestWorkflowFile(unittest.TestCase):
    def test_workflow_yaml_uses_off_peak_schedule_and_keepalive_commit(self):
        with open(WORKFLOW_PATH, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("\t", raw)
        self.assertIn("python3 keep_alive.py", raw)
        self.assertIn("17 * * * 0-4", raw)
        self.assertIn("workflow_dispatch:", raw)
        self.assertIn("always()", raw)
        if yaml is not None:
            parsed = yaml.safe_load(raw)
            triggers = parsed.get("on", parsed.get(True, {}))
            self.assertIn("schedule", triggers)
            self.assertIn("workflow_dispatch", triggers)


if __name__ == "__main__":
    unittest.main()
