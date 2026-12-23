#!/usr/bin/env python3
"""
ServiceNow PDI Keep-Alive & Deep Health Monitor.

Zero external dependencies (Python 3.9+ standard library only) so it runs in
seconds on GitHub Actions or any local machine without installing packages.

Features:
- Accepts SN_INSTANCE_URL, SN_INSTANCE, SNOW_INSTANCE_URL, or SNOW_INSTANCE
  in any format (dev12345, dev12345.service-now.com, https://dev12345.service-now.com/).
- Automatically loads a local .env file if present.
- Enforces an accurate, DST-aware Israel Shabbat window (Friday 13:00 to
  Saturday 21:00 Asia/Jerusalem) for scheduled runs while allowing manual runs.
- Retries transient network / 5xx errors with exponential backoff.
- Detects hibernating instances even when ServiceNow responds with HTTP 200 HTML.
- Exercises authenticated read probes across core tables, fetches instance release
  metadata + live ticket counts via the Aggregate Stats API, and updates a single
  clean user preference record (pdi.keepalive.last_ping) to generate genuine
  read+write activity without cluttering business tables.
- Publishes a rich Markdown health dashboard to GITHUB_STEP_SUMMARY.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# Ensure UTF-8 stdout/stderr
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


DEFAULT_TIMEOUT_SECONDS = 25
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_SECONDS = 3.0
PREFERENCE_NAME = "pdi.keepalive.last_ping"

# Core tables probed during a health pulse (lightweight limit=1, single field)
HEALTH_PROBE_TABLES = (
    ("sys_user", "Users"),
    ("change_request", "Change Requests"),
    ("incident", "Incidents"),
    ("problem", "Problems"),
    ("sc_req_item", "Requested Items (RITM)"),
)

# Tables summarized via /api/now/stats/<table>
STATS_TABLES = (
    ("incident", "active=true", "Active Incidents"),
    ("change_request", "active=true", "Active Changes"),
    ("problem", "active=true", "Active Problems"),
    ("sc_req_item", "active=true", "Active RITMs"),
    ("sys_user", "active=true", "Active Users"),
)


@dataclass
class Config:
    base_url: str
    instance_name: str
    username: str
    password: str
    mode: str = "pulse"  # "pulse" (read + clean preference write) or "readonly"
    force_run: bool = False
    event_name: str = "manual"
    timeout: int = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES


@dataclass
class HttpResult:
    status: int
    content_type: str
    latency_ms: float
    body_text: str
    json_data: Optional[Dict[str, Any]] = None
    error: str = ""

    @property
    def is_json_ok(self) -> bool:
        return self.status in (200, 201) and isinstance(self.json_data, dict) and "result" in self.json_data


@dataclass
class HealthReport:
    instance_name: str
    base_url: str
    timestamp_utc: str
    timestamp_il: str
    status: str  # "awake", "hibernating", "auth_error", "not_found", "error", "skipped_shabbat"
    http_code: int
    hint: str
    release_build: str = "Unknown"
    probes: List[Tuple[str, bool, float, int]] = field(default_factory=list)
    stats: List[Tuple[str, Optional[int]]] = field(default_factory=list)
    heartbeat_written: Optional[bool] = None
    heartbeat_detail: str = ""
    raw_snippet: str = ""


def load_dotenv(search_paths: Optional[List[str]] = None) -> None:
    """Load key=value pairs from the first existing .env file without overriding os.environ."""
    if search_paths is None:
        here = os.path.dirname(os.path.abspath(__file__))
        search_paths = [
            os.path.join(here, ".env"),
            os.path.join(os.getcwd(), ".env"),
        ]
    for path in search_paths:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        line = raw_line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, val = line.split("=", 1)
                        key = key.strip()
                        val = val.strip().strip("'\"")
                        if key and key not in os.environ:
                            os.environ[key] = val
                return
            except OSError:
                pass


def normalize_instance(raw: str) -> Tuple[str, str]:
    """
    Normalize any ServiceNow instance input into (base_url, instance_name).

    Accepts:
      - dev12345
      - dev12345.service-now.com
      - https://dev12345.service-now.com
      - https://dev12345.service-now.com/
      - https://custom.example.com/
    """
    cleaned = (raw or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("ServiceNow instance URL/name is empty.")

    if "://" not in cleaned:
        if "." not in cleaned:
            host = f"{cleaned}.service-now.com"
            name = cleaned
        else:
            host = cleaned
            name = cleaned.split(".", 1)[0]
        base_url = f"https://{host}"
    else:
        parsed = urllib.parse.urlparse(cleaned)
        if not parsed.netloc:
            raise ValueError(f"Invalid ServiceNow instance URL: {raw!r}")
        base_url = f"{parsed.scheme}://{parsed.netloc}"
        name = parsed.netloc.split(".", 1)[0]

    return base_url, name


def get_israel_now(now_utc: Optional[datetime] = None) -> datetime:
    """Return current datetime in Asia/Jerusalem (handles winter UTC+2 and summer UTC+3)."""
    utc_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    if ZoneInfo is not None:
        return utc_dt.astimezone(ZoneInfo("Asia/Jerusalem"))
    # Fallback if tzdata is unavailable
    return utc_dt


def is_shabbat_window(now_il: datetime) -> bool:
    """True from Friday 13:00 through Saturday 20:59 Israel time."""
    # Python weekday(): Monday=0 ... Friday=4, Saturday=5, Sunday=6
    return (now_il.weekday() == 4 and now_il.hour >= 13) or (
        now_il.weekday() == 5 and now_il.hour < 21
    )


def load_config(env: Optional[Dict[str, str]] = None) -> Config:
    """Build Config from environment variables (supporting SN_* and SNOW_* aliases)."""
    if env is None:
        load_dotenv()
        env = dict(os.environ)

    raw_instance = (
        env.get("SN_INSTANCE_URL")
        or env.get("SN_INSTANCE")
        or env.get("SNOW_INSTANCE_URL")
        or env.get("SNOW_INSTANCE")
        or ""
    ).strip()
    username = (env.get("SN_USERNAME") or env.get("SNOW_USERNAME") or "").strip()
    password = (env.get("SN_PASSWORD") or env.get("SNOW_PASSWORD") or "").strip()

    missing = []
    if not raw_instance:
        missing.append("SN_INSTANCE_URL (or SN_INSTANCE)")
    if not username:
        missing.append("SN_USERNAME")
    if not password:
        missing.append("SN_PASSWORD")

    if missing:
        raise ValueError(
            "Missing required ServiceNow secret(s): "
            + ", ".join(missing)
            + ". Configure them under Settings > Secrets and variables > Actions (or in a local .env file)."
        )

    base_url, instance_name = normalize_instance(raw_instance)
    mode = (env.get("KEEPALIVE_MODE") or "pulse").strip().lower()
    if mode not in ("pulse", "readonly"):
        mode = "pulse"

    force_raw = (env.get("FORCE_RUN") or "").strip().lower()
    force_run = force_raw in ("1", "true", "yes", "on")
    event_name = (env.get("GITHUB_EVENT_NAME") or "manual").strip()

    return Config(
        base_url=base_url,
        instance_name=instance_name,
        username=username,
        password=password,
        mode=mode,
        force_run=force_run,
        event_name=event_name,
    )


class ServiceNowClient:
    """Lightweight, zero-dependency ServiceNow REST client with retries."""

    def __init__(self, config: Config, sleep_fn=time.sleep):
        self.config = config
        self._sleep = sleep_fn
        token = base64.b64encode(f"{config.username}:{config.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        payload: Optional[Dict[str, Any]] = None,
        retries: Optional[int] = None,
    ) -> HttpResult:
        url = f"{self.config.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"

        headers = {
            "Authorization": self._auth_header,
            "Accept": "application/json",
            "User-Agent": "ServiceNow-PDI-KeepAlive/2.0",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempts = self.config.max_retries if retries is None else max(1, retries)
        last_result = HttpResult(status=0, content_type="", latency_ms=0.0, body_text="")

        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            start = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    latency_ms = (time.monotonic() - start) * 1000.0
                    ctype = resp.headers.get("Content-Type", "")
                    parsed = _safe_json(raw)
                    last_result = HttpResult(
                        status=resp.status,
                        content_type=ctype,
                        latency_ms=latency_ms,
                        body_text=raw,
                        json_data=parsed,
                    )
                    # Retry only on 5xx; 200 HTML hibernation won't recover in 3 seconds
                    if resp.status < 500:
                        return last_result
            except urllib.error.HTTPError as exc:
                latency_ms = (time.monotonic() - start) * 1000.0
                raw = ""
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
                last_result = HttpResult(
                    status=exc.code,
                    content_type=ctype,
                    latency_ms=latency_ms,
                    body_text=raw,
                    json_data=_safe_json(raw),
                    error=str(exc),
                )
                if exc.code not in (429, 500, 502, 503, 504):
                    return last_result
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                latency_ms = (time.monotonic() - start) * 1000.0
                last_result = HttpResult(
                    status=0,
                    content_type="",
                    latency_ms=latency_ms,
                    body_text="",
                    error=str(exc),
                )

            if attempt < attempts:
                self._sleep(DEFAULT_RETRY_BASE_SECONDS * attempt)

        return last_result


def _safe_json(text: str) -> Optional[Dict[str, Any]]:
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def diagnose_failure(res: HttpResult) -> Tuple[str, str]:
    """Map an unsuccessful HttpResult to (status_key, actionable_hint)."""
    body_lower = (res.body_text or "").lower()
    hibernating_markers = ("hibernat", "waking up", "instance is sleeping", "developer.servicenow.com")

    if res.status == 0:
        return (
            "error",
            f"No HTTP response (DNS, timeout, or connection error: {res.error or 'unknown'}). "
            "Check SN_INSTANCE_URL / SN_INSTANCE and verify the instance still exists.",
        )
    if res.status == 401:
        return (
            "auth_error",
            "HTTP 401 Unauthorized. SN_USERNAME or SN_PASSWORD is incorrect, expired, or was reset.",
        )
    if res.status == 403:
        return (
            "auth_error",
            "HTTP 403 Forbidden. The configured user lacks REST API read permissions (use an admin/rest account).",
        )
    if res.status == 404:
        return (
            "not_found",
            "HTTP 404 Not Found. The instance URL is wrong or the PDI has been reclaimed.",
        )
    if 300 <= res.status < 400 or any(m in body_lower for m in hibernating_markers):
        return (
            "hibernating",
            f"HTTP {res.status} — Instance appears to be hibernating or redirecting. "
            "Sign in to https://developer.servicenow.com to wake it up.",
        )
    if res.status >= 500:
        return (
            "hibernating",
            f"HTTP {res.status} Server Error — Instance is likely hibernating, restarting, or under maintenance. "
            "Check https://developer.servicenow.com.",
        )
    if res.status == 200 and not res.is_json_ok:
        return (
            "hibernating",
            "HTTP 200 returned non-JSON content (typical of a ServiceNow hibernation/login HTML page). "
            "Wake the instance at https://developer.servicenow.com.",
        )
    return ("error", f"Unexpected HTTP {res.status} response.")


def _fetch_release_build(client: ServiceNowClient) -> str:
    res = client.request(
        "GET",
        "/api/now/table/sys_properties",
        params={
            "sysparm_query": "nameINglide.buildname,glide.war",
            "sysparm_fields": "name,value",
            "sysparm_limit": "5",
        },
        retries=1,
    )
    if not res.is_json_ok:
        return "Unknown"
    props = {item.get("name"): item.get("value", "") for item in res.json_data.get("result", []) if isinstance(item, dict)}
    build = props.get("glide.buildname") or ""
    war = props.get("glide.war") or ""
    if build and war:
        return f"{build} ({war})"
    return build or war or "Unknown"


def _fetch_stats(client: ServiceNowClient) -> List[Tuple[str, Optional[int]]]:
    stats: List[Tuple[str, Optional[int]]] = []
    for table, query, label in STATS_TABLES:
        res = client.request(
            "GET",
            f"/api/now/stats/{table}",
            params={"sysparm_query": query, "sysparm_count": "true"},
            retries=1,
        )
        count: Optional[int] = None
        if res.is_json_ok:
            try:
                count = int(res.json_data["result"]["stats"]["count"])
            except Exception:
                count = None
        stats.append((label, count))
    return stats


def _touch_heartbeat_preference(client: ServiceNowClient, timestamp_utc: str) -> Tuple[bool, str]:
    """
    Create or update a single sys_user_preference record (pdi.keepalive.last_ping)
    owned by the authenticated user. Exercises write activity cleanly with zero
    business-table clutter.
    """
    user_res = client.request(
        "GET",
        "/api/now/table/sys_user",
        params={
            "sysparm_query": f"user_name={client.config.username}",
            "sysparm_fields": "sys_id,user_name",
            "sysparm_limit": "1",
        },
        retries=1,
    )
    user_sys_id = ""
    if user_res.is_json_ok and user_res.json_data.get("result"):
        user_sys_id = user_res.json_data["result"][0].get("sys_id", "")

    query = f"name={PREFERENCE_NAME}"
    if user_sys_id:
        query += f"^user={user_sys_id}"

    existing = client.request(
        "GET",
        "/api/now/table/sys_user_preference",
        params={"sysparm_query": query, "sysparm_fields": "sys_id", "sysparm_limit": "1"},
        retries=1,
    )
    if not existing.is_json_ok:
        return False, f"Skipped write heartbeat (HTTP {existing.status} reading sys_user_preference)"

    rows = existing.json_data.get("result", [])
    payload: Dict[str, Any] = {
        "name": PREFERENCE_NAME,
        "type": "string",
        "value": timestamp_utc,
        "description": "Updated automatically by ServiceNow-PDI-KeepAlive",
    }
    if user_sys_id:
        payload["user"] = user_sys_id

    if rows:
        pref_id = rows[0]["sys_id"]
        upd = client.request("PATCH", f"/api/now/table/sys_user_preference/{pref_id}", payload=payload, retries=1)
        if upd.is_json_ok:
            return True, f"Updated {PREFERENCE_NAME} = {timestamp_utc}"
        return False, f"Write heartbeat PATCH failed (HTTP {upd.status})"

    crt = client.request("POST", "/api/now/table/sys_user_preference", payload=payload, retries=1)
    if crt.is_json_ok:
        return True, f"Created {PREFERENCE_NAME} = {timestamp_utc}"
    return False, f"Write heartbeat POST failed (HTTP {crt.status})"


def run_keepalive(
    config: Config,
    client: Optional[ServiceNowClient] = None,
    now_utc: Optional[datetime] = None,
) -> HealthReport:
    """Execute one keep-alive & deep health-check cycle."""
    utc_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    il_dt = get_israel_now(utc_dt)

    ts_utc = utc_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    ts_il = il_dt.strftime("%A %Y-%m-%d %H:%M %Z")

    # Shabbat pause applies to scheduled runs unless explicitly forced
    if config.event_name == "schedule" and not config.force_run and is_shabbat_window(il_dt):
        return HealthReport(
            instance_name=config.instance_name,
            base_url=config.base_url,
            timestamp_utc=ts_utc,
            timestamp_il=ts_il,
            status="skipped_shabbat",
            http_code=0,
            hint=f"Shabbat window active ({ts_il}). Scheduled ping skipped cleanly.",
        )

    sn = client if client is not None else ServiceNowClient(config)

    # 1. Primary probe against sys_user (with retries)
    primary_table, primary_label = HEALTH_PROBE_TABLES[0]
    first_res = sn.request(
        "GET",
        f"/api/now/table/{primary_table}",
        params={"sysparm_limit": "1", "sysparm_fields": "sys_id"},
    )

    if not first_res.is_json_ok or not isinstance(first_res.json_data.get("result"), list):
        status_key, hint = diagnose_failure(first_res)
        return HealthReport(
            instance_name=config.instance_name,
            base_url=config.base_url,
            timestamp_utc=ts_utc,
            timestamp_il=ts_il,
            status=status_key,
            http_code=first_res.status,
            hint=hint,
            probes=[(primary_label, False, first_res.latency_ms, first_res.status)],
            raw_snippet=(first_res.body_text or first_res.error)[:400],
        )

    probes: List[Tuple[str, bool, float, int]] = [
        (primary_label, True, first_res.latency_ms, first_res.status)
    ]

    # 2. Secondary lightweight probes across core ITSM tables
    for table, label in HEALTH_PROBE_TABLES[1:]:
        res = sn.request(
            "GET",
            f"/api/now/table/{table}",
            params={"sysparm_limit": "1", "sysparm_fields": "sys_id"},
            retries=1,
        )
        ok = res.is_json_ok and isinstance(res.json_data.get("result"), list)
        probes.append((label, ok, res.latency_ms, res.status))

    # 3. Release metadata & Aggregate Stats snapshot
    release_build = _fetch_release_build(sn)
    stats = _fetch_stats(sn)

    # 4. Optional clean write heartbeat (pulse mode)
    hb_ok: Optional[bool] = None
    hb_detail = "Read-only mode"
    if config.mode == "pulse":
        hb_ok, hb_detail = _touch_heartbeat_preference(sn, ts_utc)

    return HealthReport(
        instance_name=config.instance_name,
        base_url=config.base_url,
        timestamp_utc=ts_utc,
        timestamp_il=ts_il,
        status="awake",
        http_code=first_res.status,
        hint="Instance is awake and responding normally.",
        release_build=release_build,
        probes=probes,
        stats=stats,
        heartbeat_written=hb_ok,
        heartbeat_detail=hb_detail,
    )


def format_markdown_summary(report: HealthReport) -> str:
    """Format a rich Markdown summary suitable for GITHUB_STEP_SUMMARY."""
    icons = {
        "awake": "✅",
        "skipped_shabbat": "⏸️",
        "hibernating": "😴",
        "auth_error": "🔐",
        "not_found": "🔍",
        "error": "❌",
    }
    icon = icons.get(report.status, "ℹ️")
    lines = [
        f"## {icon} ServiceNow PDI Keep-Alive — `{report.instance_name}`",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| **Status** | `{report.status}` — {report.hint} |",
        f"| **Instance** | `{report.base_url}` |",
        f"| **Release / Build** | `{report.release_build}` |",
        f"| **UTC Time** | {report.timestamp_utc} |",
        f"| **Israel Time** | {report.timestamp_il} |",
    ]
    if report.heartbeat_written is not None:
        hb_badge = "✅" if report.heartbeat_written else "⚠️"
        lines.append(f"| **Write Heartbeat** | {hb_badge} {report.heartbeat_detail} |")

    if report.probes:
        lines += [
            "",
            "### API Endpoint Probes",
            "| Endpoint | Status | HTTP | Latency |",
            "| --- | --- | --- | --- |",
        ]
        for label, ok, latency_ms, code in report.probes:
            lines.append(f"| {label} | {'✅ OK' if ok else '❌ Fail'} | `{code}` | `{latency_ms:.0f} ms` |")

    if report.stats:
        lines += [
            "",
            "### Live Instance Snapshot",
            "| Metric | Count |",
            "| --- | --- |",
        ]
        for label, count in report.stats:
            val = str(count) if count is not None else "n/a"
            lines.append(f"| {label} | `{val}` |")

    if report.raw_snippet and report.status != "awake":
        lines += [
            "",
            "### Diagnostic Snippet",
            "```text",
            report.raw_snippet,
            "```",
        ]

    lines.append("")
    return "\n".join(lines)


def write_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(markdown + "\n")
        except OSError:
            pass


def main() -> int:
    try:
        config = load_config()
    except ValueError as exc:
        msg = str(exc)
        print(f"::error title=Configuration Error::{msg}")
        write_step_summary(f"## ❌ Configuration Error\n\n{msg}\n")
        return 1

    report = run_keepalive(config)
    summary = format_markdown_summary(report)
    print(summary)
    write_step_summary(summary)

    if report.status in ("awake", "skipped_shabbat"):
        return 0

    print(f"::error title=ServiceNow PDI Keep-Alive Failed ({report.status}, HTTP {report.http_code})::{report.hint}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
