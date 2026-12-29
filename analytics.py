"""Corridor scorecard and energy / ETB financial-impact analytics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Sequence

import pandas as pd

from telemetry_simulator import CORRIDORS, PoleConfig

DEFAULT_TARIFF_ETB_PER_KWH = 2.50  # Configurable municipal reference tariff


@dataclass
class EnergyImpactTracker:
    """Accumulates estimated unserved kWh (outages) and excess/theft kWh."""

    pole_metadata: Mapping[str, PoleConfig]
    tick_seconds: float = 3.0
    tariff_etb_per_kwh: float = DEFAULT_TARIFF_ETB_PER_KWH
    unserved_kwh: float = 0.0
    theft_excess_kwh: float = 0.0
    total_delivered_kwh: float = 0.0
    low_pf_ticks: int = 0

    def reset(self) -> None:
        self.unserved_kwh = 0.0
        self.theft_excess_kwh = 0.0
        self.total_delivered_kwh = 0.0
        self.low_pf_ticks = 0

    def update(self, readings: Sequence[Dict[str, object]]) -> None:
        hours = self.tick_seconds / 3600.0
        for r in readings:
            pole_id = str(r["pole_id"])
            meta = self.pole_metadata.get(pole_id)
            if meta is None:
                continue
            expected_kw = meta.led_load_kw + meta.controller_kw + (
                meta.ev_nominal_kw if meta.has_ev_charger else 0.0
            )
            load_kw = float(r["load_kw"])
            current_a = float(r["current_a"])
            voltage_v = float(r["voltage_v"])
            pf = float(r["power_factor"])

            if current_a <= 0.05 or voltage_v < 20.0:
                self.unserved_kwh += expected_kw * hours
            else:
                self.total_delivered_kwh += load_kw * hours
                # Flag power drawn substantially above normal baseline as excess/theft
                excess_threshold = max(expected_kw + 1.5, expected_kw * 1.25)
                if load_kw > excess_threshold:
                    self.theft_excess_kwh += (load_kw - expected_kw) * hours
                if 0.05 < pf < 0.80:
                    self.low_pf_ticks += 1

    def summary(self) -> Dict[str, float]:
        theft_etb = self.theft_excess_kwh * self.tariff_etb_per_kwh
        outage_etb = self.unserved_kwh * self.tariff_etb_per_kwh
        return {
            "delivered_kwh": round(self.total_delivered_kwh, 3),
            "unserved_kwh": round(self.unserved_kwh, 3),
            "theft_excess_kwh": round(self.theft_excess_kwh, 3),
            "outage_loss_etb": round(outage_etb, 2),
            "theft_loss_etb": round(theft_etb, 2),
            "total_loss_etb": round(outage_etb + theft_etb, 2),
            "tariff_etb_per_kwh": self.tariff_etb_per_kwh,
            "low_pf_events": self.low_pf_ticks,
        }


def build_corridor_scorecard(
    latest_per_pole: pd.DataFrame,
    uptime_stats: Mapping[str, Sequence[int]],
    pole_metadata: Mapping[str, PoleConfig],
    open_incidents: Sequence[Dict[str, object]],
) -> List[Dict[str, object]]:
    """Return one summary row per Addis Ababa corridor sorted by worst health first."""
    rows: List[Dict[str, object]] = []

    for corridor in CORRIDORS:
        corr_poles = [p for p in pole_metadata.values() if p.corridor == corridor]
        pole_ids = {p.pole_id for p in corr_poles}

        healthy = sum(uptime_stats.get(pid, (0, 0))[0] for pid in pole_ids)
        total_ticks = sum(uptime_stats.get(pid, (0, 0))[1] for pid in pole_ids)
        uptime_pct = (healthy / total_ticks * 100.0) if total_ticks > 0 else 100.0

        if not latest_per_pole.empty:
            sub = latest_per_pole.loc[latest_per_pole["corridor"] == corridor]
            active_count = int(((sub["current_a"] > 0.05) & (sub["voltage_v"] >= 20.0)).sum())
            energized = sub.loc[sub["voltage_v"] >= 20.0, "voltage_v"]
            avg_v = float(energized.mean()) if not energized.empty else 0.0
            active_kw = float(sub["load_kw"].sum())
            avg_pf_series = sub.loc[sub["power_factor"] > 0.05, "power_factor"]
            avg_pf = float(avg_pf_series.mean()) if not avg_pf_series.empty else 0.0
        else:
            active_count = 0
            avg_v = 0.0
            active_kw = 0.0
            avg_pf = 0.0

        corr_inc = [i for i in open_incidents if str(i["corridor"]) == corridor]
        has_critical = any(str(i["severity"]).upper() == "CRITICAL" for i in corr_inc)
        has_high = any(str(i["severity"]).upper() == "HIGH" for i in corr_inc)
        has_feeder = any(str(i["anomaly_type"]) == "Feeder / Substation Outage" for i in corr_inc)

        if has_feeder:
            status = "FEEDER OUTAGE"
        elif has_critical:
            status = "CRITICAL"
        elif has_high:
            status = "DEGRADED"
        elif corr_inc:
            status = "WARNING"
        else:
            status = "HEALTHY"

        rows.append(
            {
                "corridor": corridor,
                "active_poles": f"{active_count} / {len(corr_poles)}",
                "uptime_pct": round(uptime_pct, 1),
                "avg_voltage_v": round(avg_v, 1),
                "active_kw": round(active_kw, 2),
                "avg_pf": round(avg_pf, 2),
                "open_incidents": len(corr_inc),
                "status": status,
                "_rank": 0 if has_feeder else (1 if has_critical else (2 if has_high else (3 if corr_inc else 4))),
            }
        )

    rows.sort(key=lambda r: (r["_rank"], r["uptime_pct"], r["corridor"]))
    return rows
