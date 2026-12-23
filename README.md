# ⏱️ ServiceNow PDI Keep-Alive & Deep Health Monitor

<div align="center">
  <h2>🇮🇱 We stand with Israel 🇮🇱</h2>
</div>

A **plug-and-play**, zero-dependency GitHub Actions monitor that checks your ServiceNow Personal Developer Instance (PDI) every hour, detects hibernation and auth errors immediately, records a clean read/write heartbeat, and publishes a live health dashboard directly in your GitHub Actions run summary.

Just add your instance name, username, and password — **no code edits, no external packages, runs out of the box.**

---

## ✨ Key Features

- **Zero-Config Plug & Play:** Accepts `SN_INSTANCE_URL` **or** `SN_INSTANCE` in any format (`dev12345`, `dev12345.service-now.com`, or `https://dev12345.service-now.com/`).
- **Zero Dependencies, Ultra-Fast:** Written in pure Python standard library (`keep_alive.py`) — no `pip install`, completes in seconds.
- **Reliable Off-Peak Scheduling (`:17`):** Runs at minute `:17` instead of `:00` to avoid GitHub Actions top-of-hour queue congestion and dropped runs.
- **Exact DST-Aware Shabbat Observance:** Automatically pauses from **Friday 13:00 to Saturday 21:00 Israel Time (`Asia/Jerusalem`)** in both winter (UTC+2) and summer (UTC+3), even if GitHub delays a scheduled trigger. Manual runs (**Run workflow**) always work on demand.
- **Deep Multi-Endpoint Health Check + Clean Write Heartbeat:**
  - Probes `sys_user`, `change_request`, `incident`, `problem`, and `sc_req_item` with latency measurements and automatic retries on transient errors.
  - Detects **hibernating instances even when ServiceNow returns HTTP `200` HTML**.
  - Pulls your live ServiceNow release/build version (`glide.buildname`) and active ticket counts via the Aggregate Stats API (`/api/now/stats/...`).
  - Updates a single clean user preference (`pdi.keepalive.last_ping`) so both read and write API paths are exercised without polluting any business tables (switchable to `readonly` mode anytime).
- **Rich GitHub Actions Dashboard (`GITHUB_STEP_SUMMARY`):** Every run prints a clean Markdown status table with release version, endpoint latency, active ticket counts, and actionable troubleshooting hints on failure.
- **60-Day Anti-Disable Protection:** Automatically pushes an empty keepalive commit every 50+ days (`if: always()`) so GitHub never auto-disables the workflow—even if your instance had temporary downtime.

---

## 📂 Repository Structure

```text
ServiceNow-PDI-KeepAlive/
├── .github/
│   └── workflows/
│       └── keep_alive.yml      # Hourly GitHub Actions workflow (:17 schedule + manual dispatch)
├── keep_alive.py               # Zero-dependency health monitor & keep-alive engine
├── tests/
│   └── test_keep_alive.py      # Stdlib unit test suite
├── LICENSE
└── README.md
```

---

## 🚀 Plug-and-Play Setup (3 Minutes)

1. **Fork or clone** this repository to your GitHub account.
2. Go to **Settings → Secrets and variables → Actions** and add **3 Repository secrets**:
   | Secret | Example | Notes |
   | --- | --- | --- |
   | `SN_INSTANCE_URL` *(or `SN_INSTANCE`)* | `dev12345` or `https://dev12345.service-now.com` | Any format works automatically |
   | `SN_USERNAME` | `admin` | ServiceNow REST/admin user |
   | `SN_PASSWORD` | `your_password` | Password for the user above |
3. Go to **Settings → Actions → General → Workflow permissions**, select **Read and write permissions**, and click **Save** *(needed for the 50-day keepalive commit)*.
4. Open the **Actions** tab, enable workflows if prompted, select **ServiceNow PDI Keep-Alive**, and click **Run workflow** once to verify a green check and view your live health dashboard.

That's it! It now runs automatically every hour (excluding Shabbat).

---

## 💻 Running Locally & Unit Tests

Create a `.env` file in the repository root (or export the variables in your shell):

```env
SN_INSTANCE_URL=https://dev12345.service-now.com
SN_USERNAME=admin
SN_PASSWORD=your_password
```

Run the monitor or test suite directly with Python 3 (no `pip install` needed):

```bash
# Run a live health pulse locally
python3 keep_alive.py

# Run all unit tests (zero external dependencies)
python3 -m unittest discover -s tests -v
```

---

## 🔍 Troubleshooting

Open any failed run in the **Actions** tab to see the exact status code, diagnostic snippet, and recommended fix:

| Status | Likely Cause | How to Fix |
| --- | --- | --- |
| `hibernating` (`3xx` / `5xx` / HTML `200`) | Instance is hibernating or restarting | Sign in to [developer.servicenow.com](https://developer.servicenow.com) to wake it up |
| `auth_error` (`401`) | Wrong or expired password | Update `SN_USERNAME` / `SN_PASSWORD` in repository secrets |
| `auth_error` (`403`) | Missing REST API roles | Use the `admin` account or grant REST table read roles |
| `not_found` (`404`) | Wrong URL or reclaimed PDI | Check your active PDI URL on [developer.servicenow.com](https://developer.servicenow.com) |
| `error` (`000`) | DNS, timeout, or connection error | Verify `SN_INSTANCE_URL` / `SN_INSTANCE` and check instance availability |

### Important ServiceNow PDI Notes
- **API calls cannot wake a hibernated PDI:** If your instance hibernates (e.g., over Shabbat or extended idle periods), wake it manually from [developer.servicenow.com](https://developer.servicenow.com).
- **10-day inactivity reclamation:** ServiceNow reclaims PDIs after ~10 days without signing in to the Developer Site. Sign in every few days and back up your work via Source Control or Update Sets.

---

## 🛑 Removing a Shut-Down Instance (Stop All Workflows)

If your ServiceNow PDI has been shut down or reclaimed and you want to keep this repository alive without running workflows for no reason:

1. **Disable the workflow in GitHub Actions:**
   - Open the **Actions** tab → click **ServiceNow PDI Keep-Alive** → click **`...`** (top right) → **Disable workflow**.
   - If any run is currently queued or in progress, open it and click **Cancel workflow**.
2. **Delete the old instance secrets:**
   - Go to **Settings → Secrets and variables → Actions**.
   - Delete `SN_INSTANCE_URL` (or `SN_INSTANCE`), `SN_USERNAME`, and `SN_PASSWORD`.
3. **Optional (in code):** Comment out the `schedule:` block in `.github/workflows/keep_alive.yml` if you want extra protection against accidental re-enabling.

## 🔄 Re-Enabling with a New Instance

1. Update `SN_INSTANCE_URL` (or `SN_INSTANCE`), `SN_USERNAME`, and `SN_PASSWORD` under **Settings → Secrets and variables → Actions**.
2. Open **Actions → ServiceNow PDI Keep-Alive** → click **Enable workflow**.
3. Click **Run workflow** once to confirm your new instance reports **✅ Awake**.
