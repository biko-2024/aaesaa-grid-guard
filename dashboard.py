"""AAESAA Smart Pole Grid Guard — Live Dash Monitoring Dashboard & REST API.

Run locally on Windows PowerShell:
    python dashboard.py

Then open http://127.0.0.1:8050/ in your browser.
Features:
  - Live Addis Ababa corridor map (click any pole to inspect Welford baseline)
  - Feeder-level vs. pole-level root-cause correlation
  - Corridor comparison scorecard + Energy & ETB theft/outage loss estimator
  - Guided Demo mode & corridor-scoped fault scenario injection
  - Incident deduplication, acknowledgement & auto-resolve lifecycle
  - Live JSON ingest API: POST /api/telemetry, GET /api/health, GET /api/incidents
  - Dual persistence: CSV logs + stdlib SQLite (grid_guard.db)
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import dash
import dash_bootstrap_components as dbc
import pandas as pd
import plotly.graph_objects as go
from dash import Input, Output, State, ctx, dcc, html
from flask import jsonify, request

from analytics import DEFAULT_TARIFF_ETB_PER_KWH, EnergyImpactTracker, build_corridor_scorecard
from grid_anomaly_detector import ALERT_FIELDS, DEFAULT_ALERTS_CSV, HybridAnomalyDetector
from incident_manager import DEFAULT_INCIDENTS_CSV, INCIDENT_FIELDS, IncidentManager
from notifier import AlertNotifier
from storage import (
    DEFAULT_DB_PATH,
    SQLiteGridStore,
    VALID_FAULT_TYPES,
    VALID_REPORT_STATUSES,
    normalize_pole_id,
)
from telemetry_simulator import (
    CORRIDORS,
    DEFAULT_TELEMETRY_CSV,
    SCENARIO_LABELS,
    TELEMETRY_FIELDS,
    SmartPoleSimulator,
    get_pole_metadata,
)
from telemetry_source import PushIngestBuffer, SimulatedTelemetrySource, validate_reading

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8050"))
REFRESH_MS = 3000
HISTORY_POINTS_PER_POLE = 35
MAX_ALERTS_DISPLAY = 60

# Palette (utility control-room aesthetic)
NAVY = "#0f1f36"
GOLD = "#f59e0b"
SLATE_BG = "#f4f6f9"
EMERALD = "#10b981"
AMBER = "#f59e0b"
ORANGE = "#f97316"
CRIMSON = "#ef4444"

SCENARIO_BUTTONS = [
    ("btn-scenario-normal", "normal", "Normal", "success"),
    ("btn-scenario-surge", "voltage_surge", "Voltage Surge", "warning"),
    ("btn-scenario-cut", "cable_cut", "Cable Cut", "danger"),
    ("btn-scenario-feeder", "feeder_outage", "Feeder Outage", "danger"),
    ("btn-scenario-overload", "overload", "Overload", "dark"),
    ("btn-scenario-pf", "low_pf", "Low PF", "info"),
]

# Scripted presentation sequence (each stage lasts 2 refresh ticks = 6s)
GUIDED_DEMO_SEQUENCE: List[Tuple[str, Optional[str], str]] = [
    ("normal", None, "Baseline normal operation across all corridors"),
    ("voltage_surge", "Piassa", "Piassa voltage surge (+15% to +25%)"),
    ("feeder_outage", "Bole-Estifanos", "Bole-Estifanos corridor-wide feeder trip"),
    ("overload", "4-Kilo", "4-Kilo illegal tap / overload spike"),
    ("low_pf", "Mexico", "Mexico degraded power factor"),
    ("normal", None, "Grid restored — auto-resolving open incidents"),
]

CORRIDOR_MAP_VIEW = {
    "All Corridors": (9.0215, 38.7600, 12.6),
    "Piassa": (9.0338, 38.7524, 15.2),
    "Bole-Estifanos": (9.0085, 38.7712, 14.3),
    "4-Kilo": (9.0355, 38.7634, 15.0),
    "Mexico": (9.0106, 38.7460, 15.0),
}

# Shared in-process pipeline backed by CSV + SQLite
simulator = SmartPoleSimulator(csv_path=DEFAULT_TELEMETRY_CSV, max_rows=2400)
telemetry_source = SimulatedTelemetrySource(simulator)
push_buffer = PushIngestBuffer(poles=telemetry_source.get_poles())
detector = HybridAnomalyDetector(alerts_csv=DEFAULT_ALERTS_CSV, max_alerts=1000)
notifier = AlertNotifier.from_env()  # Disabled by default unless env vars are set
incident_manager = IncidentManager(
    incidents_csv=DEFAULT_INCIDENTS_CSV,
    resolve_after_healthy=2,
    notifier=notifier,
)
store = SQLiteGridStore(DEFAULT_DB_PATH)
pole_metadata = get_pole_metadata(telemetry_source.get_poles())
pole_corridors = {pid: p.corridor for pid, p in pole_metadata.items()}
energy_tracker = EnergyImpactTracker(
    pole_metadata=pole_metadata,
    tick_seconds=REFRESH_MS / 1000.0,
    tariff_etb_per_kwh=DEFAULT_TARIFF_ETB_PER_KWH,
)

# Session runtime state
_uptime_stats: Dict[str, List[int]] = {}
_demo_state: Dict[str, object] = {"active": False, "tick": 0, "note": ""}


def _update_uptime(readings: List[Dict[str, object]]) -> None:
    for r in readings:
        pole_id = str(r["pole_id"])
        healthy = int(float(r["current_a"]) > 0.05 and float(r["voltage_v"]) >= 20.0)
        entry = _uptime_stats.setdefault(pole_id, [0, 0])
        entry[0] += healthy
        entry[1] += 1


def _ingest_readings(readings: List[Dict[str, object]], persist_csv: bool = True) -> List[Dict[str, object]]:
    """Run one batch of readings through detector, incidents, SQLite, and analytics."""
    if not readings:
        return []
    if persist_csv:
        simulator.write_readings(readings)
    alerts = detector.process_batch(readings, persist=persist_csv)
    incident_manager.process_cycle(readings, alerts, persist=persist_csv)
    _update_uptime(readings)
    energy_tracker.update(readings)

    # Persist to SQLite store for fast multi-day/pole history lookups
    store.write_telemetry(readings)
    if alerts:
        store.write_alerts(alerts)
    all_inc = incident_manager.list_incidents()
    if all_inc:
        store.upsert_incidents(all_inc)
    return alerts


def _compute_uptime_pct(corridor: str) -> float:
    healthy_sum = 0
    total_sum = 0
    for pole_id, (h, t) in _uptime_stats.items():
        meta = pole_metadata.get(pole_id)
        if meta is None:
            continue
        if corridor != "All Corridors" and meta.corridor != corridor:
            continue
        healthy_sum += h
        total_sum += t
    return (healthy_sum / total_sum * 100.0) if total_sum > 0 else 100.0


def _compute_offline_kw(latest_per_pole: pd.DataFrame) -> float:
    if latest_per_pole.empty:
        return 0.0
    offline_kw = 0.0
    for _, row in latest_per_pole.iterrows():
        if float(row["current_a"]) <= 0.05 or float(row["voltage_v"]) < 20.0:
            meta = pole_metadata.get(str(row["pole_id"]))
            if meta is not None:
                offline_kw += meta.led_load_kw + meta.controller_kw + (
                    meta.ev_nominal_kw if meta.has_ev_charger else 0.0
                )
    return round(offline_kw, 2)


def bootstrap_runtime_state(seed_steps: int = 18) -> None:
    """Seed baseline history and warm up Welford detectors before first render."""
    _uptime_stats.clear()
    _demo_state["active"] = False
    _demo_state["tick"] = 0
    _demo_state["note"] = ""
    energy_tracker.reset()
    detector.reset_state()
    detector.reset_alerts_csv()
    incident_manager.reset(clear_csv=True)
    store.reset()
    rows = simulator.seed_history(steps=seed_steps, step_seconds=3)
    detector.process_batch(rows, persist=False)
    store.write_telemetry(rows)
    _update_uptime(rows)
    energy_tracker.update(rows)


def _read_csv_safe(path: Path, columns: list[str]) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame(columns=columns)
    try:
        df = pd.read_csv(path)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
        return pd.DataFrame(columns=columns)
    for col in columns:
        if col not in df.columns:
            return pd.DataFrame(columns=columns)
    return df


def _load_data(corridor: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    tel_df = _read_csv_safe(DEFAULT_TELEMETRY_CSV, TELEMETRY_FIELDS)
    alert_df = _read_csv_safe(DEFAULT_ALERTS_CSV, ALERT_FIELDS)

    if not tel_df.empty:
        tel_df["timestamp_dt"] = pd.to_datetime(tel_df["timestamp"], errors="coerce")
        tel_df = tel_df.dropna(subset=["timestamp_dt"])
        if corridor != "All Corridors":
            tel_df = tel_df.loc[tel_df["corridor"] == corridor].copy()
        if not tel_df.empty:
            tel_df = tel_df.sort_values(["timestamp_dt", "pole_id"])
            latest_ts = sorted(tel_df["timestamp"].unique())[-HISTORY_POINTS_PER_POLE:]
            tel_df = tel_df.loc[tel_df["timestamp"].isin(latest_ts)].copy()

    if not alert_df.empty:
        alert_df["timestamp_dt"] = pd.to_datetime(alert_df["timestamp"], errors="coerce")
        alert_df = alert_df.dropna(subset=["timestamp_dt"])
        if corridor != "All Corridors":
            alert_df = alert_df.loc[alert_df["corridor"] == corridor].copy()
        alert_df = alert_df.sort_values(["timestamp_dt", "pole_id"], ascending=[False, True])

    return tel_df, alert_df


def _kpi_card(title: str, value: str, subtitle: str, accent_color: str) -> dbc.Card:
    return dbc.Card(
        dbc.CardBody(
            [
                html.Div(
                    title.upper(),
                    style={
                        "fontSize": "0.72rem",
                        "fontWeight": "700",
                        "letterSpacing": "0.06em",
                        "color": "#64748b",
                        "marginBottom": "0.35rem",
                    },
                ),
                html.Div(
                    value,
                    style={
                        "fontSize": "1.8rem",
                        "fontWeight": "700",
                        "color": accent_color,
                        "lineHeight": "1.15",
                    },
                ),
                html.Div(
                    subtitle,
                    style={
                        "fontSize": "0.78rem",
                        "color": "#64748b",
                        "marginTop": "0.25rem",
                    },
                ),
            ],
            className="py-3 px-3",
        ),
        style={
            "border": "none",
            "borderTop": f"4px solid {accent_color}",
            "borderRadius": "10px",
            "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)",
            "backgroundColor": "#ffffff",
        },
        className="h-100",
    )


def _severity_badge(severity: str) -> dbc.Badge:
    color_map = {"CRITICAL": "danger", "HIGH": "warning", "MEDIUM": "info"}
    return dbc.Badge(
        severity,
        color=color_map.get(severity.upper(), "secondary"),
        pill=True,
        className="px-2 py-1",
        style={"fontSize": "0.70rem", "letterSpacing": "0.03em"},
    )


def _status_badge(status: str) -> dbc.Badge:
    color_map = {
        "OPEN": "danger",
        "ACKNOWLEDGED": "warning",
        "RESOLVED": "success",
        "HEALTHY": "success",
        "WARNING": "info",
        "DEGRADED": "warning",
        "CRITICAL": "danger",
        "FEEDER OUTAGE": "danger",
    }
    return dbc.Badge(
        status,
        color=color_map.get(status.upper(), "secondary"),
        className="px-2 py-1",
        style={"fontSize": "0.68rem", "letterSpacing": "0.03em"},
    )


def _build_corridor_map(latest_per_pole: pd.DataFrame, corridor: str) -> go.Figure:
    """Build live Addis Ababa map using Plotly Scattermap (clickable markers)."""
    fig = go.Figure()
    active_sev = incident_manager.active_pole_severities(pole_corridors=pole_corridors)
    latest_by_pole = (
        {str(r["pole_id"]): r for _, r in latest_per_pole.iterrows()}
        if not latest_per_pole.empty
        else {}
    )

    color_map = {"NORMAL": EMERALD, "MEDIUM": AMBER, "HIGH": ORANGE, "CRITICAL": CRIMSON}

    corridors_to_show = CORRIDORS if corridor == "All Corridors" else [corridor]
    for corr in corridors_to_show:
        corr_poles = [p for p in pole_metadata.values() if p.corridor == corr]
        if len(corr_poles) >= 2:
            fig.add_trace(
                go.Scattermap(
                    lat=[p.latitude for p in corr_poles],
                    lon=[p.longitude for p in corr_poles],
                    mode="lines",
                    line=dict(width=2, color="rgba(15, 31, 54, 0.35)"),
                    hoverinfo="skip",
                    showlegend=False,
                )
            )

    grouped: Dict[str, List[Dict[str, object]]] = {"NORMAL": [], "MEDIUM": [], "HIGH": [], "CRITICAL": []}
    for pole in pole_metadata.values():
        if corridor != "All Corridors" and pole.corridor != corridor:
            continue
        sev = active_sev.get(pole.pole_id, "NORMAL")
        reading = latest_by_pole.get(pole.pole_id)
        voltage = float(reading["voltage_v"]) if reading is not None else 0.0
        load = float(reading["load_kw"]) if reading is not None else 0.0
        pf = float(reading["power_factor"]) if reading is not None else 0.0
        pole_type = "2x80W LED + 11kW EV" if pole.has_ev_charger else "2x80W LED"
        grouped[sev].append(
            {
                "lat": pole.latitude,
                "lon": pole.longitude,
                "size": 16 if pole.has_ev_charger else 12,
                "label": pole.pole_id,
                "custom": pole.pole_id,
                "hover": (
                    f"<b>{pole.pole_id}</b> ({pole.corridor})<br>"
                    f"Asset: {pole_type}<br>"
                    f"Status: <b>{sev}</b><br>"
                    f"Voltage: {voltage:.1f} V | Load: {load:.2f} kW | PF: {pf:.2f}<br>"
                    "<i>Click marker to inspect pole baseline</i>"
                ),
            }
        )

    for status in ("NORMAL", "MEDIUM", "HIGH", "CRITICAL"):
        pts = grouped[status]
        if not pts:
            continue
        fig.add_trace(
            go.Scattermap(
                lat=[p["lat"] for p in pts],
                lon=[p["lon"] for p in pts],
                mode="markers+text",
                name=status.title(),
                text=[p["label"] for p in pts],
                textposition="top center",
                textfont=dict(size=10, color=NAVY),
                customdata=[p["custom"] for p in pts],
                marker=dict(
                    size=[p["size"] for p in pts],
                    color=color_map[status],
                    opacity=0.95,
                ),
                hovertext=[p["hover"] for p in pts],
                hoverinfo="text",
            )
        )

    lat_c, lon_c, zoom = CORRIDOR_MAP_VIEW.get(corridor, CORRIDOR_MAP_VIEW["All Corridors"])
    fig.update_layout(
        title=dict(
            text=f"Addis Ababa Smart Corridor Map — {corridor} (click a pole to inspect)",
            font=dict(size=15, color=NAVY),
        ),
        map=dict(
            style="open-street-map",
            center=dict(lat=lat_c, lon=lon_c),
            zoom=zoom,
        ),
        margin=dict(l=12, r=12, t=46, b=12),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=0.01,
            xanchor="left",
            x=0.01,
            bgcolor="rgba(255,255,255,0.88)",
            font=dict(size=11),
        ),
        paper_bgcolor="#ffffff",
        height=340,
    )
    return fig


def _build_scorecard_panel(
    latest_per_pole: pd.DataFrame,
    open_incidents: List[Dict[str, object]],
) -> html.Div:
    rows_data = build_corridor_scorecard(
        latest_per_pole=latest_per_pole,
        uptime_stats=_uptime_stats,
        pole_metadata=pole_metadata,
        open_incidents=open_incidents,
    )
    header = html.Thead(
        html.Tr(
            [
                html.Th("Corridor"),
                html.Th("Active"),
                html.Th("Uptime"),
                html.Th("Avg V"),
                html.Th("Load kW"),
                html.Th("Avg PF"),
                html.Th("Open"),
                html.Th("Status"),
            ]
        ),
        style={"backgroundColor": "#f1f5f9", "fontSize": "0.78rem"},
    )
    body_rows = [
        html.Tr(
            [
                html.Td(html.Strong(r["corridor"]), className="text-nowrap"),
                html.Td(r["active_poles"], className="text-nowrap"),
                html.Td(f"{r['uptime_pct']:.1f}%", className="text-nowrap"),
                html.Td(f"{r['avg_voltage_v']:.1f} V", className="text-nowrap"),
                html.Td(f"{r['active_kw']:.2f}", className="text-nowrap"),
                html.Td(f"{r['avg_pf']:.2f}", className="text-nowrap"),
                html.Td(str(r["open_incidents"]), className="text-nowrap"),
                html.Td(_status_badge(str(r["status"]))),
            ],
            style={"fontSize": "0.82rem"},
        )
        for r in rows_data
    ]
    return dbc.Table([header, html.Tbody(body_rows)], bordered=False, hover=True, responsive=True, size="sm", className="mb-0 align-middle")


def _build_energy_panel() -> html.Div:
    summary = energy_tracker.summary()
    return html.Div(
        [
            dbc.Row(
                [
                    dbc.Col(
                        [
                            html.Div("Delivered Energy", style={"fontSize": "0.72rem", "color": "#64748b", "fontWeight": "600"}),
                            html.Div(f"{summary['delivered_kwh']:.3f} kWh", style={"fontSize": "1.15rem", "fontWeight": "700", "color": NAVY}),
                        ],
                        xs=6,
                        className="mb-2",
                    ),
                    dbc.Col(
                        [
                            html.Div("Unserved (Outages)", style={"fontSize": "0.72rem", "color": "#64748b", "fontWeight": "600"}),
                            html.Div(f"{summary['unserved_kwh']:.3f} kWh", style={"fontSize": "1.15rem", "fontWeight": "700", "color": CRIMSON if summary["unserved_kwh"] > 0 else EMERALD}),
                        ],
                        xs=6,
                        className="mb-2",
                    ),
                    dbc.Col(
                        [
                            html.Div("Excess / Theft Load", style={"fontSize": "0.72rem", "color": "#64748b", "fontWeight": "600"}),
                            html.Div(f"{summary['theft_excess_kwh']:.3f} kWh", style={"fontSize": "1.15rem", "fontWeight": "700", "color": ORANGE if summary["theft_excess_kwh"] > 0 else EMERALD}),
                        ],
                        xs=6,
                        className="mb-2",
                    ),
                    dbc.Col(
                        [
                            html.Div("Est. Revenue Impact", style={"fontSize": "0.72rem", "color": "#64748b", "fontWeight": "600"}),
                            html.Div(f"{summary['total_loss_etb']:.2f} ETB", style={"fontSize": "1.15rem", "fontWeight": "700", "color": CRIMSON if summary["total_loss_etb"] > 0 else EMERALD}),
                        ],
                        xs=6,
                        className="mb-2",
                    ),
                ]
            ),
            html.Div(
                f"Tariff: {summary['tariff_etb_per_kwh']:.2f} ETB/kWh · "
                f"Low PF events: {summary['low_pf_events']} · "
                f"Outage loss: {summary['outage_loss_etb']:.2f} ETB · Theft loss: {summary['theft_loss_etb']:.2f} ETB",
                style={"fontSize": "0.72rem", "color": "#64748b"},
            ),
        ],
        className="px-3 py-2",
    )


def _build_voltage_figure(tel_df: pd.DataFrame, alert_df: pd.DataFrame) -> go.Figure:
    fig = go.Figure()

    if not tel_df.empty:
        for pole_id, grp in tel_df.groupby("pole_id", sort=True):
            fig.add_trace(
                go.Scatter(
                    x=grp["timestamp_dt"],
                    y=grp["voltage_v"],
                    mode="lines",
                    name=pole_id,
                    line=dict(width=1.8),
                    opacity=0.82,
                    hovertemplate=f"<b>{pole_id}</b><br>Time: %{{x|%H:%M:%S}}<br>Voltage: %{{y:.1f}} V<extra></extra>",
                )
            )

        if not alert_df.empty:
            v_alerts = alert_df.loc[
                alert_df["anomaly_type"].isin(["Voltage Sag/Surge", "Sudden Outage / Cable Cut"])
            ]
            if not v_alerts.empty:
                merged = v_alerts.merge(
                    tel_df[["timestamp", "pole_id", "voltage_v", "timestamp_dt"]],
                    on=["timestamp", "pole_id"],
                    how="inner",
                    suffixes=("", "_tel"),
                )
                if not merged.empty:
                    fig.add_trace(
                        go.Scatter(
                            x=merged["timestamp_dt_tel"],
                            y=merged["voltage_v"],
                            mode="markers",
                            name="Voltage / Outage Anomaly",
                            marker=dict(color=CRIMSON, size=10, symbol="x", line=dict(width=1.5, color="#7f1d1d")),
                            customdata=merged[["pole_id", "anomaly_type", "severity"]],
                            hovertemplate=(
                                "<b>ANOMALY: %{customdata[0]}</b><br>"
                                "Type: %{customdata[1]} (%{customdata[2]})<br>"
                                "Time: %{x|%H:%M:%S}<br>Voltage: %{y:.1f} V<extra></extra>"
                            ),
                        )
                    )

    fig.add_hline(y=220, line_dash="dot", line_color="#64748b", annotation_text="220V Nominal", annotation_position="top left", annotation_font=dict(size=10, color="#64748b"))
    fig.add_hline(y=242, line_dash="dash", line_color=AMBER, annotation_text="242V (+10%)", annotation_position="top right", annotation_font=dict(size=10, color="#b45309"))
    fig.add_hline(y=198, line_dash="dash", line_color=ORANGE, annotation_text="198V (-10%)", annotation_position="bottom right", annotation_font=dict(size=10, color="#c2410c"))

    fig.update_layout(
        title=dict(text="Feeder Voltage (V) vs Time", font=dict(size=15, color=NAVY)),
        xaxis=dict(title="Time", gridcolor="#e2e8f0", tickformat="%H:%M:%S"),
        yaxis=dict(title="Voltage (V)", gridcolor="#e2e8f0", range=[-10, 295]),
        margin=dict(l=52, r=20, t=48, b=42),
        paper_bgcolor="#ffffff",
        plot_bgcolor="#f8fafc",
        hovermode="closest",
        legend=dict(orientation="h", yanchor="top", y=-0.22, xanchor="left", x=0, font=dict(size=10)),
        height=350,
    )
    return fig


def _build_load_figure(tel_df: pd.DataFrame, alert_df: pd.DataFrame) -> go.Figure:
    fig = go.Figure()

    if not tel_df.empty:
        for pole_id, grp in tel_df.groupby("pole_id", sort=True):
            fig.add_trace(
                go.Scatter(
                    x=grp["timestamp_dt"],
                    y=grp["load_kw"],
                    mode="lines",
                    name=pole_id,
                    line=dict(width=1.8),
                    opacity=0.82,
                    hovertemplate=f"<b>{pole_id}</b><br>Time: %{{x|%H:%M:%S}}<br>Load: %{{y:.2f}} kW<extra></extra>",
                )
            )

        if not alert_df.empty:
            l_alerts = alert_df.loc[
                alert_df["anomaly_type"].isin(["Overload Spike", "Sudden Outage / Cable Cut"])
            ]
            if not l_alerts.empty:
                merged = l_alerts.merge(
                    tel_df[["timestamp", "pole_id", "load_kw", "timestamp_dt"]],
                    on=["timestamp", "pole_id"],
                    how="inner",
                    suffixes=("", "_tel"),
                )
                if not merged.empty:
                    colors = [
                        CRIMSON if t == "Sudden Outage / Cable Cut" else ORANGE
                        for t in merged["anomaly_type"]
                    ]
                    fig.add_trace(
                        go.Scatter(
                            x=merged["timestamp_dt_tel"],
                            y=merged["load_kw"],
                            mode="markers",
                            name="Load / Outage Anomaly",
                            marker=dict(color=colors, size=10, symbol="diamond", line=dict(width=1.2, color="#7c2d12")),
                            customdata=merged[["pole_id", "anomaly_type", "severity"]],
                            hovertemplate=(
                                "<b>ANOMALY: %{customdata[0]}</b><br>"
                                "Type: %{customdata[1]} (%{customdata[2]})<br>"
                                "Time: %{x|%H:%M:%S}<br>Load: %{y:.2f} kW<extra></extra>"
                            ),
                        )
                    )

    fig.add_hline(y=11.8, line_dash="dash", line_color=CRIMSON, annotation_text="11.8 kW Max Rating", annotation_position="top right", annotation_font=dict(size=10, color="#b91c1c"))

    fig.update_layout(
        title=dict(text="Pole Load (kW) vs Time", font=dict(size=15, color=NAVY)),
        xaxis=dict(title="Time", gridcolor="#e2e8f0", tickformat="%H:%M:%S"),
        yaxis=dict(title="Load (kW)", gridcolor="#e2e8f0", rangemode="tozero"),
        margin=dict(l=52, r=20, t=48, b=42),
        paper_bgcolor="#ffffff",
        plot_bgcolor="#f8fafc",
        hovermode="closest",
        legend=dict(orientation="h", yanchor="top", y=-0.22, xanchor="left", x=0, font=dict(size=10)),
        height=350,
    )
    return fig


def _build_incidents_table(
    incidents: List[Dict[str, object]],
    confirmations: Optional[Dict[str, int]] = None,
) -> html.Div:
    if not incidents:
        return html.Div(
            "No incidents recorded for the selected corridor. All poles operating normally.",
            className="text-muted text-center py-4",
            style={"fontSize": "0.9rem"},
        )

    conf_map = confirmations or {}
    header = html.Thead(
        html.Tr(
            [
                html.Th("Incident ID"),
                html.Th("Status"),
                html.Th("Pole / Feeder"),
                html.Th("Corridor"),
                html.Th("Anomaly Type"),
                html.Th("Severity"),
                html.Th("Hits"),
                html.Th("9101 Conf."),
                html.Th("Duration"),
                html.Th("Last Seen"),
                html.Th("Message"),
            ]
        ),
        style={"position": "sticky", "top": 0, "backgroundColor": "#f1f5f9", "zIndex": 1},
    )

    rows = [
        html.Tr(
            [
                html.Td(html.Strong(str(inc["incident_id"])), className="text-nowrap", style={"fontFamily": "monospace", "fontSize": "0.8rem"}),
                html.Td(_status_badge(str(inc["status"]))),
                html.Td(html.Strong(str(inc["pole_id"])), className="text-nowrap"),
                html.Td(str(inc["corridor"]), className="text-nowrap"),
                html.Td(str(inc["anomaly_type"]), className="text-nowrap"),
                html.Td(_severity_badge(str(inc["severity"]))),
                html.Td(str(inc["alert_count"]), className="text-nowrap"),
                html.Td(
                    dbc.Badge(f"{conf_map[str(inc['incident_id'])]}", color="primary", pill=True)
                    if conf_map.get(str(inc["incident_id"]), 0) > 0
                    else html.Span("0", className="text-muted"),
                    className="text-nowrap",
                ),
                html.Td(f"{int(inc['duration_sec'])}s", className="text-nowrap"),
                html.Td(str(inc["last_seen"]), className="text-nowrap", style={"fontFamily": "monospace", "fontSize": "0.78rem"}),
                html.Td(str(inc["message"]), style={"fontSize": "0.8rem", "color": "#334155"}),
            ]
        )
        for inc in incidents[:MAX_ALERTS_DISPLAY]
    ]

    return html.Div(
        dbc.Table([header, html.Tbody(rows)], bordered=False, hover=True, responsive=True, size="sm", className="mb-0 align-middle"),
        style={"maxHeight": "300px", "overflowY": "auto"},
    )


def _build_citizen_reports_table(reports: List[Dict[str, object]]) -> html.Div:
    if not reports:
        return html.Div(
            "No 9101 citizen reports submitted for the selected corridor yet. "
            "Use 'Report 9101' or the Telegram bot to submit one.",
            className="text-muted text-center py-4",
            style={"fontSize": "0.9rem"},
        )

    header = html.Thead(
        html.Tr(
            [
                html.Th("Ticket"),
                html.Th("Status"),
                html.Th("Pole ID"),
                html.Th("Corridor"),
                html.Th("Fault Type"),
                html.Th("Correlation"),
                html.Th("Location"),
                html.Th("Created At"),
                html.Th("Notes"),
            ]
        ),
        style={"position": "sticky", "top": 0, "backgroundColor": "#f1f5f9", "zIndex": 1},
    )

    rows = []
    for rep in reports[:MAX_ALERTS_DISPLAY]:
        linked = rep.get("linked_incident_id")
        corr_badge = (
            dbc.Badge(f"CONFIRMED: {linked}", color="danger", className="px-2 py-1", style={"fontSize": "0.68rem"})
            if linked
            else dbc.Badge("PENDING_VERIFICATION", color="warning", className="px-2 py-1", style={"fontSize": "0.68rem"})
        )
        lat = rep.get("latitude")
        lon = rep.get("longitude")
        gps_text = f"{float(lat):.4f}, {float(lon):.4f}" if (lat is not None and lon is not None) else "—"
        if rep.get("photo_file_id"):
            gps_text += " (📷)"
        rows.append(
            html.Tr(
                [
                    html.Td(html.Strong(f"#9101-{rep['id']}"), className="text-nowrap", style={"fontFamily": "monospace", "fontSize": "0.8rem"}),
                    html.Td(_status_badge(str(rep["status"]))),
                    html.Td(html.Strong(str(rep["pole_id"])), className="text-nowrap"),
                    html.Td(str(rep["corridor"]), className="text-nowrap"),
                    html.Td(str(rep["fault_type"]), className="text-nowrap"),
                    html.Td(corr_badge, className="text-nowrap"),
                    html.Td(gps_text, className="text-nowrap", style={"fontSize": "0.78rem", "color": "#475569"}),
                    html.Td(str(rep["created_at"]), className="text-nowrap", style={"fontFamily": "monospace", "fontSize": "0.78rem"}),
                    html.Td(str(rep.get("notes") or ""), style={"fontSize": "0.8rem", "color": "#334155"}),
                ]
            )
        )

    return html.Div(
        dbc.Table([header, html.Tbody(rows)], bordered=False, hover=True, responsive=True, size="sm", className="mb-0 align-middle"),
        style={"maxHeight": "300px", "overflowY": "auto"},
    )


def _build_alerts_table(alert_df: pd.DataFrame) -> html.Div:
    if alert_df.empty:
        return html.Div(
            "No raw grid alerts logged for the selected corridor.",
            className="text-muted text-center py-4",
            style={"fontSize": "0.9rem"},
        )

    display_df = alert_df.head(MAX_ALERTS_DISPLAY)
    header = html.Thead(
        html.Tr(
            [
                html.Th("Timestamp"),
                html.Th("Pole ID"),
                html.Th("Corridor"),
                html.Th("Anomaly Type"),
                html.Th("Severity"),
                html.Th("Metric"),
                html.Th("Z-Score"),
                html.Th("Message"),
            ]
        ),
        style={"position": "sticky", "top": 0, "backgroundColor": "#f1f5f9", "zIndex": 1},
    )

    rows = [
        html.Tr(
            [
                html.Td(str(row["timestamp"]), className="text-nowrap", style={"fontFamily": "monospace", "fontSize": "0.8rem"}),
                html.Td(html.Strong(str(row["pole_id"])), className="text-nowrap"),
                html.Td(str(row["corridor"]), className="text-nowrap"),
                html.Td(str(row["anomaly_type"]), className="text-nowrap"),
                html.Td(_severity_badge(str(row["severity"]))),
                html.Td(f"{float(row['metric_value']):.2f}", className="text-nowrap"),
                html.Td(f"{float(row['z_score']):.2f}", className="text-nowrap"),
                html.Td(str(row["message"]), style={"fontSize": "0.82rem", "color": "#334155"}),
            ]
        )
        for _, row in display_df.iterrows()
    ]

    return html.Div(
        dbc.Table([header, html.Tbody(rows)], bordered=False, hover=True, responsive=True, size="sm", className="mb-0 align-middle"),
        style={"maxHeight": "300px", "overflowY": "auto"},
    )


def _build_pole_modal_content(pole_id: str) -> Tuple[str, html.Div]:
    meta = pole_metadata.get(pole_id)
    if meta is None:
        return f"Pole {pole_id}", html.Div("Pole metadata not found.")

    baseline = detector.get_pole_baseline(pole_id)
    history = store.get_pole_history(pole_id, limit=30)
    pole_type = "2×80W LED + 11kW EV Charger" if meta.has_ev_charger else "2×80W LED Luminaire"
    feeder_id = f"{meta.corridor.upper()}-FEEDER"
    pole_incidents = [
        inc
        for inc in incident_manager.list_incidents(corridor=meta.corridor)
        if inc["pole_id"] in (pole_id, feeder_id)
    ][:8]

    # Current & Power Factor mini chart
    fig = go.Figure()
    if history:
        ts_vals = [h["timestamp"][11:] for h in history]
        fig.add_trace(go.Scatter(x=ts_vals, y=[h["current_a"] for h in history], name="Current (A)", line=dict(color="#2563eb", width=2)))
        fig.add_trace(go.Scatter(x=ts_vals, y=[h["power_factor"] for h in history], name="Power Factor", yaxis="y2", line=dict(color=EMERALD, width=2, dash="dot")))
    fig.update_layout(
        title=dict(text="Recent Current (A) & Power Factor", font=dict(size=13, color=NAVY)),
        xaxis=dict(title="Time", gridcolor="#e2e8f0"),
        yaxis=dict(title="Current (A)", gridcolor="#e2e8f0"),
        yaxis2=dict(title="PF", overlaying="y", side="right", range=[0, 1.05]),
        margin=dict(l=46, r=46, t=38, b=36),
        legend=dict(orientation="h", y=1.15, x=0, font=dict(size=10)),
        height=230,
        paper_bgcolor="#ffffff",
        plot_bgcolor="#f8fafc",
    )

    if baseline:
        z = baseline["z_threshold"]
        baseline_table = dbc.Table(
            [
                html.Thead(html.Tr([html.Th("Metric"), html.Th("Mean"), html.Th("Std Dev"), html.Th(f"Band (±{z}σ)")])),
                html.Tbody(
                    [
                        html.Tr([html.Td("Voltage (V)"), html.Td(f"{baseline['voltage_mean']:.2f}"), html.Td(f"{baseline['voltage_std']:.2f}"), html.Td(f"{baseline['voltage_mean'] - z * baseline['voltage_std']:.1f} – {baseline['voltage_mean'] + z * baseline['voltage_std']:.1f}")]),
                        html.Tr([html.Td("Load (kW)"), html.Td(f"{baseline['load_mean']:.3f}"), html.Td(f"{baseline['load_std']:.3f}"), html.Td(f"{max(0.0, baseline['load_mean'] - z * baseline['load_std']):.2f} – {baseline['load_mean'] + z * baseline['load_std']:.2f}")]),
                        html.Tr([html.Td("Current (A)"), html.Td(f"{baseline['current_mean']:.3f}"), html.Td(f"{baseline['current_std']:.3f}"), html.Td(f"{max(0.0, baseline['current_mean'] - z * baseline['current_std']):.2f} – {baseline['current_mean'] + z * baseline['current_std']:.2f}")]),
                        html.Tr([html.Td("Power Factor"), html.Td(f"{baseline['pf_mean']:.3f}"), html.Td(f"{baseline['pf_std']:.3f}"), html.Td(f"{max(0.0, baseline['pf_mean'] - z * baseline['pf_std']):.2f} – {min(1.0, baseline['pf_mean'] + z * baseline['pf_std']):.2f}")]),
                    ]
                ),
            ],
            size="sm",
            bordered=False,
            hover=True,
            className="mb-2",
        )
        sample_note = f"Welford rolling window: {baseline['samples']} / {baseline['window_size']} healthy sample(s)"
    else:
        baseline_table = html.Div("Baseline not warmed up yet.", className="text-muted small mb-2")
        sample_note = ""

    inc_section = (
        dbc.Table(
            [
                html.Thead(html.Tr([html.Th("ID"), html.Th("Status"), html.Th("Type"), html.Th("Last Seen")])),
                html.Tbody(
                    [
                        html.Tr([html.Td(i["incident_id"]), html.Td(_status_badge(str(i["status"]))), html.Td(i["anomaly_type"]), html.Td(i["last_seen"])])
                        for i in pole_incidents
                    ]
                ),
            ],
            size="sm",
            bordered=False,
            className="mb-0",
        )
        if pole_incidents
        else html.Div("No incidents recorded for this pole.", className="text-muted small")
    )

    body = html.Div(
        [
            html.Div(
                [
                    dbc.Badge(meta.corridor, color="primary", className="me-2"),
                    dbc.Badge(pole_type, color="secondary", className="me-2"),
                    html.Span(f"GPS: {meta.latitude:.4f}, {meta.longitude:.4f}", className="text-muted small"),
                ],
                className="mb-3",
            ),
            dcc.Graph(figure=fig, config={"displayModeBar": False}, className="mb-3"),
            html.H6("Live Welford Rolling Baseline", className="fw-bold", style={"color": NAVY, "fontSize": "0.9rem"}),
            baseline_table,
            html.Div(sample_note, className="text-muted small mb-3"),
            html.H6("Recent Pole & Feeder Incidents", className="fw-bold", style={"color": NAVY, "fontSize": "0.9rem"}),
            inc_section,
        ]
    )
    return f"Pole Inspector — {pole_id}", body


def _register_api_routes(server) -> None:
    """Expose lightweight REST ingest & status endpoints on Dash's Flask server."""

    @server.route("/api/health", methods=["GET"])
    def api_health():
        return jsonify(
            {
                "status": "ok",
                "source": telemetry_source.source_name,
                "active_scenario": simulator.scenario,
                "target_corridor": simulator.target_corridor or "All Corridors",
                "guided_demo_active": bool(_demo_state["active"]),
                "poles": len(pole_metadata),
                "sqlite_counts": store.counts(),
                "energy_impact": energy_tracker.summary(),
            }
        )

    @server.route("/api/incidents", methods=["GET"])
    def api_incidents():
        corridor = request.args.get("corridor")
        return jsonify({"incidents": incident_manager.list_incidents(corridor=corridor)})

    @server.route("/api/telemetry", methods=["POST"])
    def api_ingest_telemetry():
        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify({"error": "Request body must be valid JSON"}), 400
        items = payload if isinstance(payload, list) else [payload]
        if not items:
            return jsonify({"error": "Empty telemetry payload"}), 400

        accepted: List[Dict[str, object]] = []
        try:
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each telemetry item must be a JSON object")
                clean = validate_reading(item)
                push_buffer.push(clean)
                accepted.append(clean)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        batch = push_buffer.read_batch(persist=True)
        alerts = _ingest_readings(batch, persist_csv=True)
        return jsonify(
            {
                "accepted": len(accepted),
                "alerts_triggered": len(alerts),
                "alerts": alerts,
            }
        ), 201

    # ------------------------------------------------------------------
    # 9101 Citizen Outage Dispatch Endpoints
    # ------------------------------------------------------------------

    @server.route("/api/reports", methods=["POST"])
    def api_create_report():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400

        corridor = str(payload.get("corridor", "")).strip()
        pole_id_raw = str(payload.get("pole_id", "")).strip()
        fault_type = str(payload.get("fault_type", "")).strip()
        telegram_user_id = str(payload.get("telegram_user_id", "web-9101")).strip() or "web-9101"
        if not corridor or not pole_id_raw or not fault_type:
            return jsonify({"error": "corridor, pole_id, and fault_type are required"}), 400

        canonical_pole = normalize_pole_id(pole_id_raw)
        # Ensure latest in-memory incidents are synced into SQLite before correlation
        all_inc = incident_manager.list_incidents()
        if all_inc:
            store.upsert_incidents(all_inc)

        try:
            report = store.add_report(
                telegram_user_id=telegram_user_id,
                corridor=corridor,
                pole_id=canonical_pole,
                fault_type=fault_type,
                latitude=payload.get("latitude"),
                longitude=payload.get("longitude"),
                photo_file_id=payload.get("photo_file_id"),
                notes=str(payload.get("notes", "")),
            )
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400

        return jsonify(
            {
                "report_id": report["id"],
                "ticket": f"#9101-{report['id']}",
                "pole_id": report["pole_id"],
                "corridor": report["corridor"],
                "fault_type": report["fault_type"],
                "linked_incident_id": report["linked_incident_id"],
                "correlation_status": report["correlation_status"],
                "status": report["status"],
                "report": report,
            }
        ), 201

    @server.route("/api/reports", methods=["GET"])
    def api_list_reports():
        status = request.args.get("status")
        corridor = request.args.get("corridor")
        reports = store.get_reports(status=status, corridor=corridor)
        return jsonify({"reports": reports, "count": len(reports)})

    @server.route("/api/reports/<int:report_id>", methods=["PATCH"])
    def api_update_report(report_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "status" not in payload:
            return jsonify({"error": "JSON body with 'status' is required"}), 400

        new_status = str(payload["status"]).strip().upper()
        if new_status not in VALID_REPORT_STATUSES:
            return jsonify({"error": f"status must be one of {list(VALID_REPORT_STATUSES)}"}), 400

        updated = store.update_report_status(
            report_id=report_id,
            status=new_status,
            notes=str(payload["notes"]) if "notes" in payload and payload["notes"] is not None else None,
        )
        if updated is None:
            return jsonify({"error": f"Report {report_id} not found"}), 404

        notified = False
        tg_user = str(updated.get("telegram_user_id", ""))
        if tg_user.isdigit():
            if new_status == "RESOLVED":
                msg = (
                    f"Update on ticket #9101-{report_id}: "
                    f"Thank you — {updated['pole_id']} ({updated['corridor']}) has been marked RESOLVED."
                )
            else:
                msg = (
                    f"Update on ticket #9101-{report_id}: "
                    f"Status for {updated['pole_id']} ({updated['corridor']}) is now {new_status}."
                )
            notified = notifier.send_direct_message(tg_user, msg)

        return jsonify({"report": updated, "telegram_notified": notified})


def create_app() -> dash.Dash:
    """Create and configure the Dash application."""
    app = dash.Dash(
        __name__,
        external_stylesheets=[dbc.themes.FLATLY],
        title="AAESAA Smart Pole Grid Guard",
        suppress_callback_exceptions=False,
    )
    _register_api_routes(app.server)

    corridor_options = [{"label": "All Corridors", "value": "All Corridors"}] + [
        {"label": c, "value": c} for c in CORRIDORS
    ]

    app.layout = html.Div(
        style={"backgroundColor": SLATE_BG, "minHeight": "100vh", "paddingBottom": "2rem"},
        children=[
            dcc.Interval(id="refresh-interval", interval=REFRESH_MS, n_intervals=0),
            dcc.Download(id="download-report"),
            # Click-a-Pole Inspector Modal
            dbc.Modal(
                [
                    dbc.ModalHeader(dbc.ModalTitle(id="pole-modal-title")),
                    dbc.ModalBody(id="pole-modal-body"),
                    dbc.ModalFooter(dbc.Button("Close", id="pole-modal-close", color="secondary", size="sm")),
                ],
                id="pole-modal",
                size="lg",
                is_open=False,
            ),
            # 9101 Citizen Report Simulator Modal
            dbc.Modal(
                [
                    dbc.ModalHeader(dbc.ModalTitle("Submit 9101 Citizen Outage Report")),
                    dbc.ModalBody(
                        [
                            dbc.Row(
                                [
                                    dbc.Col(
                                        [
                                            html.Label("Corridor", className="fw-semibold small mb-1"),
                                            dcc.Dropdown(
                                                id="report-corridor-input",
                                                options=[{"label": c, "value": c} for c in CORRIDORS],
                                                value="Piassa",
                                                clearable=False,
                                            ),
                                        ],
                                        md=6,
                                        className="mb-3",
                                    ),
                                    dbc.Col(
                                        [
                                            html.Label("Pole ID", className="fw-semibold small mb-1"),
                                            dcc.Dropdown(
                                                id="report-pole-input",
                                                options=[{"label": pid, "value": pid} for pid in sorted(pole_metadata)],
                                                value="AA-PIA-02",
                                                clearable=False,
                                            ),
                                        ],
                                        md=6,
                                        className="mb-3",
                                    ),
                                ]
                            ),
                            html.Label("Fault Type", className="fw-semibold small mb-1"),
                            dcc.Dropdown(
                                id="report-fault-input",
                                options=[{"label": f, "value": f} for f in VALID_FAULT_TYPES],
                                value="Dark Pole",
                                clearable=False,
                                className="mb-3",
                            ),
                            html.Label("Notes (optional)", className="fw-semibold small mb-1"),
                            dbc.Input(
                                id="report-notes-input",
                                type="text",
                                placeholder="e.g., Dark pole near roundabout",
                                className="mb-2",
                            ),
                            html.Div(id="report-submit-feedback", className="mt-2"),
                        ]
                    ),
                    dbc.ModalFooter(
                        [
                            dbc.Button("Submit Report", id="report-submit-btn", color="primary", size="sm", n_clicks=0),
                            dbc.Button("Close", id="report-modal-close", color="secondary", size="sm", n_clicks=0),
                        ]
                    ),
                ],
                id="report-modal",
                is_open=False,
            ),
            # Header
            html.Div(
                style={
                    "backgroundColor": NAVY,
                    "borderBottom": f"3px solid {GOLD}",
                    "padding": "0.95rem 1.5rem",
                    "color": "#ffffff",
                    "boxShadow": "0 2px 10px rgba(0,0,0,0.12)",
                },
                children=dbc.Container(
                    fluid=True,
                    children=dbc.Row(
                        [
                            dbc.Col(
                                [
                                    html.Div(
                                        [
                                            html.Span(
                                                "AAESAA",
                                                style={
                                                    "backgroundColor": GOLD,
                                                    "color": NAVY,
                                                    "fontWeight": "800",
                                                    "fontSize": "0.72rem",
                                                    "letterSpacing": "0.08em",
                                                    "padding": "0.2rem 0.45rem",
                                                    "borderRadius": "4px",
                                                    "marginRight": "0.6rem",
                                                },
                                            ),
                                            html.Span("Smart Pole Grid Guard", style={"fontSize": "1.3rem", "fontWeight": "700"}),
                                        ],
                                        className="d-flex align-items-center",
                                    ),
                                    html.Div(
                                        "Addis Ababa Smart Streetlight Power Monitoring, Root-Cause Correlation & Anomaly Detection",
                                        style={"fontSize": "0.82rem", "color": "#cbd5e1", "marginTop": "0.15rem"},
                                    ),
                                ],
                                md=8,
                            ),
                            dbc.Col(
                                html.Div(
                                    [
                                        html.Div(id="active-scenario-badge", className="mb-1"),
                                        html.Div(id="last-updated-text", style={"fontSize": "0.75rem", "color": "#94a3b8"}),
                                    ],
                                    className="text-md-end mt-2 mt-md-0",
                                ),
                                md=4,
                            ),
                        ],
                        align="center",
                    ),
                ),
            ),
            # Main Content
            dbc.Container(
                fluid=True,
                className="px-4 mt-4",
                children=[
                    # Control Toolbar
                    dbc.Card(
                        dbc.CardBody(
                            dbc.Row(
                                [
                                    dbc.Col(
                                        [
                                            html.Label("Corridor Filter & Fault Scope", className="fw-semibold mb-1", style={"fontSize": "0.78rem", "color": "#475569"}),
                                            dcc.Dropdown(id="corridor-filter", options=corridor_options, value="All Corridors", clearable=False, style={"fontSize": "0.88rem"}),
                                        ],
                                        xs=12,
                                        xl=2,
                                    ),
                                    dbc.Col(
                                        [
                                            html.Label("Fault Scenario Injector (scoped to corridor)", className="fw-semibold mb-1", style={"fontSize": "0.78rem", "color": "#475569"}),
                                            html.Div(
                                                dbc.ButtonGroup(
                                                    [
                                                        dbc.Button(label, id=btn_id, color=color, outline=(code != "normal"), size="sm", n_clicks=0, className="fw-semibold px-2")
                                                        for btn_id, code, label, color in SCENARIO_BUTTONS
                                                    ],
                                                    className="flex-wrap",
                                                )
                                            ),
                                        ],
                                        xs=12,
                                        xl=6,
                                        className="mt-3 mt-xl-0",
                                    ),
                                    dbc.Col(
                                        [
                                            html.Label("Operations & Demo", className="fw-semibold mb-1 d-block", style={"fontSize": "0.78rem", "color": "#475569"}),
                                            dbc.ButtonGroup(
                                                [
                                                    dbc.Button("Guided Demo", id="demo-toggle-btn", color="info", outline=True, size="sm", n_clicks=0),
                                                    dbc.Button("Report 9101", id="open-report-btn", color="warning", outline=True, size="sm", n_clicks=0),
                                                    dbc.Button("Acknowledge", id="ack-all-btn", color="primary", outline=True, size="sm", n_clicks=0),
                                                    dbc.Button("Export CSV", id="export-csv-btn", color="secondary", outline=True, size="sm", n_clicks=0),
                                                    dbc.Button("Clear", id="clear-alerts-btn", color="secondary", outline=True, size="sm", n_clicks=0),
                                                ],
                                                className="w-100 flex-wrap",
                                            ),
                                        ],
                                        xs=12,
                                        xl=4,
                                        className="mt-3 mt-xl-0",
                                    ),
                                ],
                                align="end",
                            ),
                            className="py-3",
                        ),
                        style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.05)", "marginBottom": "1.25rem"},
                    ),
                    # KPI Row
                    html.Div(id="kpi-row", className="mb-3"),
                    # Map + Scorecard / Energy Row
                    dbc.Row(
                        [
                            dbc.Col(
                                dbc.Card(
                                    dbc.CardBody(dcc.Graph(id="corridor-map", config={"displayModeBar": False, "scrollZoom": True}), className="p-2"),
                                    style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)"},
                                ),
                                xs=12,
                                lg=7,
                                className="mb-3",
                            ),
                            dbc.Col(
                                [
                                    dbc.Card(
                                        [
                                            dbc.CardHeader(
                                                html.Span("Corridor Comparison Scorecard", className="fw-bold", style={"color": NAVY, "fontSize": "0.9rem"}),
                                                style={"backgroundColor": "#ffffff", "borderBottom": "1px solid #e2e8f0", "padding": "0.55rem 0.9rem"},
                                            ),
                                            dbc.CardBody(html.Div(id="corridor-scorecard"), className="p-0"),
                                        ],
                                        style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)", "marginBottom": "0.9rem", "overflow": "hidden"},
                                    ),
                                    dbc.Card(
                                        [
                                            dbc.CardHeader(
                                                html.Span("Energy & Revenue Impact (Session)", className="fw-bold", style={"color": NAVY, "fontSize": "0.9rem"}),
                                                style={"backgroundColor": "#ffffff", "borderBottom": "1px solid #e2e8f0", "padding": "0.55rem 0.9rem"},
                                            ),
                                            dbc.CardBody(html.Div(id="energy-impact-panel"), className="p-0"),
                                        ],
                                        style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)", "overflow": "hidden"},
                                    ),
                                ],
                                xs=12,
                                lg=5,
                                className="mb-3",
                            ),
                        ]
                    ),
                    # Live Telemetry Charts Row
                    dbc.Row(
                        [
                            dbc.Col(
                                dbc.Card(
                                    dbc.CardBody(dcc.Graph(id="voltage-chart", config={"displayModeBar": False}), className="p-2"),
                                    style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)"},
                                ),
                                xs=12,
                                lg=6,
                                className="mb-3",
                            ),
                            dbc.Col(
                                dbc.Card(
                                    dbc.CardBody(dcc.Graph(id="load-chart", config={"displayModeBar": False}), className="p-2"),
                                    style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)"},
                                ),
                                xs=12,
                                lg=6,
                                className="mb-3",
                            ),
                        ]
                    ),
                    # Incidents & Raw Alerts Tabbed Panel
                    dbc.Card(
                        [
                            dbc.CardHeader(
                                dbc.Row(
                                    [
                                        dbc.Col(
                                            dbc.Tabs(
                                                [
                                                    dbc.Tab(label="Active & Recent Incidents", tab_id="tab-incidents"),
                                                    dbc.Tab(label="Citizen Reports (9101)", tab_id="tab-reports"),
                                                    dbc.Tab(label="Raw Alerts Log", tab_id="tab-alerts"),
                                                ],
                                                id="log-tabs",
                                                active_tab="tab-incidents",
                                            ),
                                            md=8,
                                        ),
                                        dbc.Col(
                                            html.Span(id="alerts-count-caption", className="text-muted", style={"fontSize": "0.8rem"}),
                                            md=4,
                                            className="text-md-end mt-2 mt-md-0",
                                        ),
                                    ],
                                    align="center",
                                ),
                                style={"backgroundColor": "#ffffff", "borderBottom": "1px solid #e2e8f0", "paddingBottom": "0.35rem"},
                            ),
                            dbc.CardBody(html.Div(id="alerts-table-container"), className="p-0"),
                        ],
                        style={"border": "none", "borderRadius": "10px", "boxShadow": "0 2px 8px rgba(15, 31, 54, 0.06)", "overflow": "hidden"},
                    ),
                    # Footer
                    html.Div(
                        "API: POST /api/telemetry · POST/GET/PATCH /api/reports · GET /api/health · GET /api/incidents  |  "
                        "Storage: SQLite (grid_guard.db) + CSV logs  |  Auto-refresh: 3s",
                        className="text-center text-muted mt-3",
                        style={"fontSize": "0.76rem"},
                    ),
                ],
            ),
        ],
    )

    @app.callback(
        Output("kpi-row", "children"),
        Output("corridor-map", "figure"),
        Output("corridor-scorecard", "children"),
        Output("energy-impact-panel", "children"),
        Output("voltage-chart", "figure"),
        Output("load-chart", "figure"),
        Output("alerts-table-container", "children"),
        Output("alerts-count-caption", "children"),
        Output("active-scenario-badge", "children"),
        Output("last-updated-text", "children"),
        Output("btn-scenario-normal", "outline"),
        Output("btn-scenario-surge", "outline"),
        Output("btn-scenario-cut", "outline"),
        Output("btn-scenario-feeder", "outline"),
        Output("btn-scenario-overload", "outline"),
        Output("btn-scenario-pf", "outline"),
        Output("demo-toggle-btn", "outline"),
        Output("demo-toggle-btn", "children"),
        Input("refresh-interval", "n_intervals"),
        Input("corridor-filter", "value"),
        Input("log-tabs", "active_tab"),
        Input("btn-scenario-normal", "n_clicks"),
        Input("btn-scenario-surge", "n_clicks"),
        Input("btn-scenario-cut", "n_clicks"),
        Input("btn-scenario-feeder", "n_clicks"),
        Input("btn-scenario-overload", "n_clicks"),
        Input("btn-scenario-pf", "n_clicks"),
        Input("demo-toggle-btn", "n_clicks"),
        Input("ack-all-btn", "n_clicks"),
        Input("clear-alerts-btn", "n_clicks"),
    )
    def update_dashboard(
        n_intervals: int,
        corridor: str,
        active_tab: str,
        _n_normal: int,
        _n_surge: int,
        _n_cut: int,
        _n_feeder: int,
        _n_overload: int,
        _n_pf: int,
        _n_demo: int,
        _n_ack: int,
        _n_clear: int,
    ):
        trigger = ctx.triggered_id
        selected_corridor = corridor or "All Corridors"
        btn_to_scenario = {btn_id: code for btn_id, code, _, _ in SCENARIO_BUTTONS}

        def _advance_demo() -> None:
            tick = int(_demo_state["tick"])
            stage_idx = (tick // 2) % len(GUIDED_DEMO_SEQUENCE)
            sc_code, sc_corr, note = GUIDED_DEMO_SEQUENCE[stage_idx]
            simulator.set_scenario(sc_code, corridor=sc_corr)
            _demo_state["note"] = note
            _demo_state["tick"] = tick + 1

        if trigger in btn_to_scenario:
            _demo_state["active"] = False
            _demo_state["note"] = ""
            target_corr = None if selected_corridor == "All Corridors" else selected_corridor
            simulator.set_scenario(btn_to_scenario[trigger], corridor=target_corr)
            _ingest_readings(telemetry_source.read_batch(persist=False), persist_csv=True)
        elif trigger == "demo-toggle-btn":
            _demo_state["active"] = not bool(_demo_state["active"])
            if _demo_state["active"]:
                _demo_state["tick"] = 0
                _advance_demo()
                _ingest_readings(telemetry_source.read_batch(persist=False), persist_csv=True)
            else:
                _demo_state["note"] = ""
                simulator.set_scenario("normal")
        elif trigger == "ack-all-btn":
            incident_manager.acknowledge_all(corridor=selected_corridor, persist=True)
            store.upsert_incidents(incident_manager.list_incidents())
        elif trigger == "clear-alerts-btn":
            detector.reset_alerts_csv()
            incident_manager.reset(clear_csv=True)
            store.clear_incidents_and_alerts()
            store.clear_citizen_reports()
            energy_tracker.reset()
        elif trigger == "refresh-interval" and n_intervals > 0:
            if _demo_state["active"]:
                _advance_demo()
            _ingest_readings(telemetry_source.read_batch(persist=False), persist_csv=True)

        # Load full telemetry snapshot for scorecard, corridor-filtered for charts
        all_tel_df, _ = _load_data("All Corridors")
        all_latest = (
            all_tel_df.sort_values("timestamp_dt").groupby("pole_id", as_index=False).last()
            if not all_tel_df.empty
            else pd.DataFrame(columns=TELEMETRY_FIELDS)
        )
        all_open_incidents = incident_manager.list_incidents(statuses=("OPEN", "ACKNOWLEDGED"))

        tel_df, alert_df = _load_data(selected_corridor)
        incidents = incident_manager.list_incidents(corridor=selected_corridor)
        open_incidents = [i for i in incidents if i["status"] in ("OPEN", "ACKNOWLEDGED")]

        if not tel_df.empty:
            latest_per_pole = tel_df.sort_values("timestamp_dt").groupby("pole_id", as_index=False).last()
            total_poles = len(latest_per_pole)
            outage_poles = int(((latest_per_pole["current_a"] <= 0.05) | (latest_per_pole["voltage_v"] < 20.0)).sum())
            active_poles = total_poles - outage_poles
            energized = latest_per_pole.loc[latest_per_pole["voltage_v"] > 20.0, "voltage_v"]
            avg_voltage = float(energized.mean()) if not energized.empty else 0.0
            offline_kw = _compute_offline_kw(latest_per_pole)
        else:
            latest_per_pole = pd.DataFrame(columns=TELEMETRY_FIELDS)
            total_poles = outage_poles = active_poles = 0
            avg_voltage = offline_kw = 0.0

        uptime_pct = _compute_uptime_pct(selected_corridor)
        total_alerts = len(alert_df)
        voltage_color = EMERALD if (198.0 <= avg_voltage <= 242.0) else CRIMSON
        if avg_voltage == 0.0 and total_poles > 0:
            voltage_color = CRIMSON
        active_color = EMERALD if outage_poles == 0 else (AMBER if outage_poles <= 2 else CRIMSON)
        inc_color = EMERALD if len(open_incidents) == 0 else (ORANGE if len(open_incidents) <= 3 else CRIMSON)
        outage_color = EMERALD if outage_poles == 0 else CRIMSON

        kpi_row = dbc.Row(
            [
                dbc.Col(_kpi_card("Active Poles / Uptime", f"{active_poles} / {total_poles}", f"Uptime {uptime_pct:.1f}% · {selected_corridor}", active_color), xs=12, sm=6, lg=3, className="mb-2"),
                dbc.Col(_kpi_card("Open Incidents", f"{len(open_incidents)}", f"{total_alerts} raw alert(s) logged", inc_color), xs=12, sm=6, lg=3, className="mb-2"),
                dbc.Col(_kpi_card("Critical Outages", f"{outage_poles}", f"Offline load: {offline_kw:.2f} kW", outage_color), xs=12, sm=6, lg=3, className="mb-2"),
                dbc.Col(_kpi_card("Avg Grid Voltage (V)", f"{avg_voltage:.1f} V", "Nominal: 220.0 V AC (±10%)", voltage_color), xs=12, sm=6, lg=3, className="mb-2"),
            ]
        )

        map_fig = _build_corridor_map(latest_per_pole, selected_corridor)
        scorecard_ui = _build_scorecard_panel(all_latest, all_open_incidents)
        energy_ui = _build_energy_panel()
        voltage_fig = _build_voltage_figure(tel_df, alert_df)
        load_fig = _build_load_figure(tel_df, alert_df)

        if active_tab == "tab-alerts":
            table_content = _build_alerts_table(alert_df)
            caption = f"Showing {min(total_alerts, MAX_ALERTS_DISPLAY)} of {total_alerts} raw alert(s)"
        elif active_tab == "tab-reports":
            reports = store.get_reports(corridor=selected_corridor)
            open_rep = sum(1 for r in reports if r["status"] in ("OPEN", "ACKNOWLEDGED"))
            table_content = _build_citizen_reports_table(reports)
            caption = f"{open_rep} open/acked · {len(reports)} total 9101 report(s)"
        else:
            confirmations = store.count_confirmations_by_incident()
            table_content = _build_incidents_table(incidents, confirmations=confirmations)
            caption = f"{len(open_incidents)} open/acked · {len(incidents)} total incident(s)"

        active_code = simulator.scenario
        scenario_label = SCENARIO_LABELS.get(active_code, active_code)
        scope_label = simulator.target_corridor or "All Corridors"
        badge_color_map = {
            "normal": "success",
            "voltage_surge": "warning",
            "voltage_sag": "warning",
            "voltage_sag_surge": "warning",
            "cable_cut": "danger",
            "feeder_outage": "danger",
            "overload": "danger",
            "low_pf": "info",
        }
        badge_text = f"Scenario: {scenario_label} ({scope_label})"
        if _demo_state["active"]:
            badge_text = f"DEMO: {_demo_state['note']}"
        badge = dbc.Badge(badge_text, color=badge_color_map.get(active_code, "secondary"), className="px-3 py-2", style={"fontSize": "0.78rem"})
        updated_text = f"Last updated: {datetime.now().strftime('%H:%M:%S')} (3s auto-refresh)"
        demo_active = bool(_demo_state["active"])

        return (
            kpi_row,
            map_fig,
            scorecard_ui,
            energy_ui,
            voltage_fig,
            load_fig,
            table_content,
            caption,
            badge,
            updated_text,
            active_code != "normal",
            active_code != "voltage_surge",
            active_code != "cable_cut",
            active_code != "feeder_outage",
            active_code != "overload",
            active_code != "low_pf",
            not demo_active,
            "Stop Demo" if demo_active else "Guided Demo",
        )

    @app.callback(
        Output("pole-modal", "is_open"),
        Output("pole-modal-title", "children"),
        Output("pole-modal-body", "children"),
        Input("corridor-map", "clickData"),
        Input("pole-modal-close", "n_clicks"),
        State("pole-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_pole_inspector(click_data, _close_clicks, is_open):
        if ctx.triggered_id == "pole-modal-close":
            return False, dash.no_update, dash.no_update
        if not click_data or not click_data.get("points"):
            return is_open, dash.no_update, dash.no_update
        point = click_data["points"][0]
        pole_id = point.get("customdata") or point.get("text")
        if not pole_id or pole_id not in pole_metadata:
            return is_open, dash.no_update, dash.no_update
        title, body = _build_pole_modal_content(str(pole_id))
        return True, title, body

    @app.callback(
        Output("download-report", "data"),
        Input("export-csv-btn", "n_clicks"),
        State("corridor-filter", "value"),
        State("log-tabs", "active_tab"),
        prevent_initial_call=True,
    )
    def export_report(n_clicks: int, corridor: str, active_tab: str):
        if not n_clicks:
            return dash.no_update
        selected_corridor = corridor or "All Corridors"
        slug = selected_corridor.lower().replace(" ", "_")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if active_tab == "tab-alerts":
            _, alert_df = _load_data(selected_corridor)
            export_df = alert_df[ALERT_FIELDS] if not alert_df.empty else pd.DataFrame(columns=ALERT_FIELDS)
            return dcc.send_data_frame(export_df.to_csv, f"aaesaa_alerts_{slug}_{ts}.csv", index=False)

        if active_tab == "tab-reports":
            reports = store.get_reports(corridor=selected_corridor)
            export_df = pd.DataFrame(reports) if reports else pd.DataFrame(
                columns=["id", "corridor", "pole_id", "fault_type", "linked_incident_id", "correlation_status", "status", "created_at", "notes"]
            )
            return dcc.send_data_frame(export_df.to_csv, f"aaesaa_9101_reports_{slug}_{ts}.csv", index=False)

        incidents = incident_manager.list_incidents(corridor=selected_corridor)
        export_df = pd.DataFrame(incidents, columns=INCIDENT_FIELDS) if incidents else pd.DataFrame(columns=INCIDENT_FIELDS)
        return dcc.send_data_frame(export_df.to_csv, f"aaesaa_incidents_{slug}_{ts}.csv", index=False)

    @app.callback(
        Output("report-modal", "is_open"),
        Output("report-submit-feedback", "children"),
        Output("report-notes-input", "value"),
        Input("open-report-btn", "n_clicks"),
        Input("report-modal-close", "n_clicks"),
        Input("report-submit-btn", "n_clicks"),
        State("report-corridor-input", "value"),
        State("report-pole-input", "value"),
        State("report-fault-input", "value"),
        State("report-notes-input", "value"),
        State("report-modal", "is_open"),
        prevent_initial_call=True,
    )
    def handle_report_modal(
        _open_clicks,
        _close_clicks,
        submit_clicks,
        rep_corridor,
        rep_pole,
        rep_fault,
        rep_notes,
        is_open,
    ):
        trig = ctx.triggered_id
        if trig == "open-report-btn":
            return True, "", ""
        if trig == "report-modal-close":
            return False, "", ""
        if trig == "report-submit-btn" and submit_clicks:
            all_inc = incident_manager.list_incidents()
            if all_inc:
                store.upsert_incidents(all_inc)
            meta = pole_metadata.get(str(rep_pole))
            report = store.add_report(
                telegram_user_id="web-9101",
                corridor=str(rep_corridor),
                pole_id=str(rep_pole),
                fault_type=str(rep_fault),
                latitude=meta.latitude if meta else None,
                longitude=meta.longitude if meta else None,
                notes=str(rep_notes or ""),
            )
            if report["linked_incident_id"]:
                msg = dbc.Alert(
                    f"Ticket #9101-{report['id']} linked to open incident {report['linked_incident_id']} (CONFIRMED_OPEN_INCIDENT).",
                    color="danger",
                    className="py-2 px-3 mb-0 small",
                )
            else:
                msg = dbc.Alert(
                    f"Ticket #9101-{report['id']} logged as PENDING_VERIFICATION (no active telemetry anomaly on {report['pole_id']}).",
                    color="warning",
                    className="py-2 px-3 mb-0 small",
                )
            return True, msg, ""
        return is_open, dash.no_update, dash.no_update

    @app.callback(
        Output("report-pole-input", "options"),
        Output("report-pole-input", "value"),
        Input("report-corridor-input", "value"),
    )
    def filter_report_poles(corridor: str):
        poles = sorted(pid for pid, meta in pole_metadata.items() if meta.corridor == corridor)
        return [{"label": p, "value": p} for p in poles], (poles[0] if poles else None)

    return app


bootstrap_runtime_state(seed_steps=18)
app = create_app()
server = app.server  # WSGI entry point for gunicorn / cloud hosting


if __name__ == "__main__":
    print(f"Starting AAESAA Smart Pole Grid Guard at http://{HOST}:{PORT}/")
    app.run(host=HOST, port=PORT, debug=False)
