# AAESAA Smart Pole Grid Guard

A Windows-friendly Python monitoring & anomaly detection prototype for Addis Ababa's smart streetlight corridors (**Piassa**, **Bole-Estifanos**, **4-Kilo**, and **Mexico**).

It runs entirely on local Python packages (`Dash 4.x`, `Plotly`, `Pandas`, `dash-bootstrap-components`) and stores runtime data in plain CSV files (`telemetry.csv`, `alerts.csv`, `incidents.csv`)—no Npcap, packet-capture drivers, or external database required.

---

## How It Supports AAESAA Power Monitoring & Control

Modern smart streetlight corridors combine `2×80 W` LED luminaires with roadside `11 kW` EV charging loads. Grid Guard gives operators real-time visibility into four key risks:

1. **Cable cuts and feeder outages** (vandalism, copper theft, tripped breakers) that suddenly drop pole current to `0 A`.
2. **Voltage sags and surges** outside the nominal `220 V ±10%` (`198–242 V`) band that degrade LED drivers or EV charging hardware.
3. **Overload and unmetered power-theft spikes**, including sub-threshold illegal taps on LED-only poles and EV circuits pushed above rating.
4. **Low power factor** (`PF < 0.80`), which increases feeder losses and signals degrading ballasts or inductive loads.

Repeated alerts for the same pole and fault type are grouped into a single tracked **incident** (`OPEN` → `ACKNOWLEDGED` → `RESOLVED`) to prevent alert fatigue and speed up field dispatch.

---

## Architecture

```text
telemetry_source.py  (SimulatedTelemetrySource | CsvReplayTelemetrySource | PushIngestBuffer)
         │
         ▼
telemetry_simulator.py  ──►  telemetry.csv
         │
         ▼
grid_anomaly_detector.py (HybridAnomalyDetector: hard rules + Welford Z-score)
         │
         ├──►  alerts.csv
         ▼
incident_manager.py  ──►  incidents.csv   ──►  notifier.py (optional, disabled by default)
         │
         ▼
dashboard.py  (Dash 4.5 + Bootstrap UI on http://127.0.0.1:8050/, 3s refresh)
```

### Files

| File | Responsibility |
| --- | --- |
| `telemetry_simulator.py` | Simulates 12 smart poles with approximate Addis Ababa coordinates (`Piassa`, `Bole-Estifanos`, `4-Kilo`, `Mexico`), `2×80 W` LED + optional `11 kW` EV loads, and corridor-scoped fault injection. Writes `telemetry.csv`. |
| `telemetry_source.py` | Pluggable `TelemetrySource` protocol plus `SimulatedTelemetrySource`, `CsvReplayTelemetrySource`, and `PushIngestBuffer` (MQTT/LoRaWAN/HTTP adapter boundary). |
| `grid_anomaly_detector.py` | `HybridAnomalyDetector` combining a per-pole sliding window (`collections.deque`) + Welford online Z-score with physical safety limits. Excludes anomalous readings from baseline updates. Writes `alerts.csv`. |
| `incident_manager.py` | Deduplicates repeated alerts into tracked incidents with `first_seen`, `last_seen`, `duration_sec`, `alert_count`, `acknowledge`, auto-resolve, and **feeder-level vs. pole-level root-cause correlation**. Writes `incidents.csv`. |
| `analytics.py` | Computes the 4-corridor comparison scorecard and session **kWh / ETB** outage & power-theft revenue impact (`2.50 ETB/kWh` default tariff). |
| `storage.py` | Zero-dependency stdlib `sqlite3` persistence store (`grid_guard.db`) for telemetry, alerts, incidents, and **9101 citizen reports** alongside CSV exports. |
| `telegram_bot.py` | Optional polling Telegram bot (3-tap inline keyboard) that posts citizen outage reports to `POST /api/reports` for automatic correlation with open Grid Guard incidents. |
| `notifier.py` | Optional webhook/Telegram dispatch hook for critical incidents and citizen ticket updates (disabled by default unless `GRID_GUARD_NOTIFY_ENABLED=true`). |
| `dashboard.py` | Dash + Bootstrap control-room UI with clickable Addis Ababa corridor map (opens **Pole Inspector Modal** with live Welford baselines), corridor scorecard, energy/ETB impact panel, **Guided Demo** mode, **Report 9101** modal, tabbed Incidents / **Citizen Reports (9101)** / Raw Alerts views, **Export CSV**, and Flask REST API (`POST /api/telemetry`, `POST/GET/PATCH /api/reports`, `GET /api/health`, `GET /api/incidents`). |
| `benchmark_grid.py` | Runs both the clean 4-scenario benchmark and a realistic noisy/borderline **stress benchmark + ablation** (`Thresholds-Only` vs `Welford-Only` vs `Hybrid`), saving results to `benchmark_results.json`. |
| `tests/test_grid_detector.py` | Core detector & simulator schema unit tests. |
| `tests/test_extensions.py` | Tests for incident lifecycle, notifier filtering, pole coordinates, CSV replay, and push-ingest validation. |
| `requirements.txt` / `.gitignore` / `.github/workflows/ci.yml` | Dependency bounds, runtime CSV ignores, and Windows CI check. |

---

## Quick Start (Windows PowerShell)

```powershell
# 1. Run all unit & integration tests
python -m unittest discover -s tests -v

# 2. Run clean 4-scenario benchmark + noisy stress ablation
python benchmark_grid.py

# 3. Start the live dashboard
python dashboard.py
```

Open **http://127.0.0.1:8050/** in your browser.

### 9101 Citizen Outage Dispatch & Telegram Bot

Submit citizen reports via the dashboard's **Report 9101** button, the REST API (`POST /api/reports`, `GET /api/reports`, `PATCH /api/reports/<id>`), or the optional Telegram bot:

```powershell
# Optional: run the Telegram bot locally against localhost or your Render URL
pip install python-telegram-bot
$env:TELEGRAM_BOT_TOKEN = "<token-from-@BotFather>"
$env:GRID_GUARD_API_URL = "http://127.0.0.1:8050"
python telegram_bot.py
```

Short pole IDs like `PIA-01` are automatically normalized to `AA-PIA-01`. Reports matching an active pole or corridor-feeder incident are marked **`CONFIRMED_OPEN_INCIDENT`** and increment the incident's **`9101 Conf.`** count; unmatched reports are logged as **`PENDING_VERIFICATION`**.

### Live Telemetry Ingest API

Push real JSON meter frames (from an ESP32, gateway script, or PowerShell) directly into the running dashboard:

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8050/api/telemetry `
  -ContentType "application/json" `
  -Body '{"timestamp":"2026-12-29 14:45:00","pole_id":"AA-PIA-01","corridor":"Piassa","voltage_v":262.5,"current_a":0.71,"power_factor":0.95,"load_kw":0.177}'
```

Health and incident readouts are available at `GET /api/health` and `GET /api/incidents`.

### Dashboard Tips
- **Click any pole marker** on the map to inspect its live Welford rolling baseline (`mean ± 3.5σ`), Current/PF curves, and recent incidents.
- **Corridor Filter & Fault Scope**: Pick `Piassa`, `Bole-Estifanos`, `4-Kilo`, or `Mexico` to zoom the map and scope fault injection to that corridor.
- **Feeder Outage vs. Cable Cut**: **Feeder Outage** drops all 3 poles in the corridor together and collapses them into a single `Feeder / Substation Outage` incident; **Cable Cut** drops 1 pole.
- **Guided Demo**: Click **Guided Demo** for an automated hands-free presentation cycling through all scenarios and auto-recovery.
- **Operations**: Click **Acknowledge** to mark open incidents acknowledged, **Export CSV** to download a shift handover report, or **Clear** to reset logs.

*(Optional)* Run the simulator standalone:

```powershell
python telemetry_simulator.py --steps 20 --scenario overload --corridor Bole-Estifanos --reset
```

*(Optional)* Enable outbound critical-incident notifications via environment variables:

```powershell
$env:GRID_GUARD_NOTIFY_ENABLED = "true"
$env:GRID_GUARD_WEBHOOK_URL = "https://your-webhook.example/hook"
# or Telegram:
$env:GRID_GUARD_TELEGRAM_BOT_TOKEN = "<token>"
$env:GRID_GUARD_TELEGRAM_CHAT_ID = "<chat-id>"
```

---

## Moving to Real Field Hardware

Replace `SimulatedTelemetrySource(simulator)` in `dashboard.py` with `CsvReplayTelemetrySource("field_logs.csv")` to replay exported gateway logs, or feed live MQTT / LoRaWAN / Modbus frames into `PushIngestBuffer.push(...)` using the standard schema:

`timestamp,pole_id,corridor,voltage_v,current_a,power_factor,load_kw`

---

## Deploying to Render (Free Tier)

This repository includes `Procfile` and `render.yaml` configured with `gunicorn dashboard:server --workers 1 --threads 4` (single worker preserves the in-process simulator and Welford baselines; `/api/health` is used for health checks).

1. Push the repository to GitHub.
2. On [Render](https://render.com), click **New +** → **Blueprint** (or **Web Service**) and select your `aaesaa-grid-guard` repository.
3. Click **Apply** / **Deploy** — Render installs `requirements.txt`, starts Gunicorn, and gives you a live HTTPS URL.
