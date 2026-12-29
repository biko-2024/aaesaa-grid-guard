"""Incident deduplication, acknowledgement, and auto-resolve lifecycle manager.

Groups repeated per-pole alerts for the same anomaly_type into one tracked
incident so operators avoid alert fatigue (1 cut cable = 1 open incident with
live duration & alert_count, not 20 duplicate rows per minute).
"""

from __future__ import annotations

import csv
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from notifier import AlertNotifier

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_INCIDENTS_CSV = BASE_DIR / "incidents.csv"

INCIDENT_FIELDS = [
    "incident_id",
    "pole_id",
    "corridor",
    "anomaly_type",
    "severity",
    "status",
    "first_seen",
    "last_seen",
    "resolved_at",
    "duration_sec",
    "alert_count",
    "latest_metric",
    "latest_z_score",
    "message",
]

_SEVERITY_RANK = {"MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, _TS_FORMAT)


class IncidentManager:
    """Thread-safe incident tracker backed by incidents.csv."""

    def __init__(
        self,
        incidents_csv: Optional[Path | str] = DEFAULT_INCIDENTS_CSV,
        resolve_after_healthy: int = 2,
        notifier: Optional[AlertNotifier] = None,
        max_incidents: int = 500,
    ) -> None:
        self.incidents_csv = Path(incidents_csv) if incidents_csv is not None else None
        self.resolve_after_healthy = max(1, resolve_after_healthy)
        self.notifier = notifier
        self.max_incidents = max_incidents
        self._lock = threading.Lock()
        self._counter = 0
        self._incidents: Dict[str, Dict[str, object]] = {}
        self._active_by_key: Dict[Tuple[str, str], str] = {}
        self._healthy_streaks: Dict[str, int] = {}

    def reset(self, clear_csv: bool = True) -> None:
        """Clear in-memory incidents and optionally truncate incidents.csv."""
        with self._lock:
            self._counter = 0
            self._incidents.clear()
            self._active_by_key.clear()
            self._healthy_streaks.clear()
        if clear_csv and self.incidents_csv is not None:
            self._persist_csv()

    def _correlate_feeder_outages(
        self,
        readings: Sequence[Dict[str, object]],
        alerts: Sequence[Dict[str, object]],
    ) -> Tuple[List[Dict[str, object]], set[str]]:
        """Collapse simultaneous corridor-wide outages into one feeder incident.

        If all poles (>=2) in a corridor drop with 'Sudden Outage / Cable Cut'
        in the same cycle, emit a single 'Feeder / Substation Outage' alert so
        dispatch sends a substation crew instead of chasing N pole-cut tickets.
        """
        poles_per_corridor: Dict[str, set[str]] = {}
        for r in readings:
            poles_per_corridor.setdefault(str(r["corridor"]), set()).add(str(r["pole_id"]))

        outage_alerts_by_corridor: Dict[str, List[Dict[str, object]]] = {}
        non_outage_or_partial: List[Dict[str, object]] = []
        for a in alerts:
            if str(a["anomaly_type"]) == "Sudden Outage / Cable Cut":
                outage_alerts_by_corridor.setdefault(str(a["corridor"]), []).append(a)
            else:
                non_outage_or_partial.append(a)

        correlated_alerts: List[Dict[str, object]] = list(non_outage_or_partial)
        feeder_outage_corridors: set[str] = set()

        for corridor, corr_outages in outage_alerts_by_corridor.items():
            total_in_corr = len(poles_per_corridor.get(corridor, set()))
            outaged_poles = {str(a["pole_id"]) for a in corr_outages}
            if total_in_corr >= 2 and len(outaged_poles) >= total_in_corr:
                feeder_outage_corridors.add(corridor)
                sample = corr_outages[0]
                feeder_id = f"{corridor.upper()}-FEEDER"
                correlated_alerts.append(
                    {
                        "timestamp": sample["timestamp"],
                        "pole_id": feeder_id,
                        "corridor": corridor,
                        "anomaly_type": "Feeder / Substation Outage",
                        "severity": "CRITICAL",
                        "metric_value": 0.0,
                        "z_score": sample["z_score"],
                        "message": (
                            f"Corridor-wide feeder trip affecting all {len(outaged_poles)} poles "
                            f"in {corridor} ({', '.join(sorted(outaged_poles))}) — dispatch substation crew"
                        ),
                    }
                )
            else:
                correlated_alerts.extend(corr_outages)

        return correlated_alerts, feeder_outage_corridors

    def process_cycle(
        self,
        readings: Sequence[Dict[str, object]],
        alerts: Sequence[Dict[str, object]],
        persist: bool = True,
    ) -> List[Dict[str, object]]:
        """Update incidents from one telemetry batch and its generated alerts.

        Returns any newly opened or escalated incidents from this cycle.
        """
        notifications: List[Tuple[Dict[str, object], str]] = []
        changed_events: List[Dict[str, object]] = []
        correlated_alerts, feeder_corridors = self._correlate_feeder_outages(readings, alerts)
        alerted_poles = {str(a["pole_id"]) for a in correlated_alerts}
        # Poles in a corridor-wide feeder outage should not count as healthy
        raw_outage_poles = {str(a["pole_id"]) for a in alerts}
        corridor_by_pole = {str(r["pole_id"]): str(r["corridor"]) for r in readings}

        with self._lock:
            # 1) Open or update incidents for all correlated alerts in this batch
            for alert in correlated_alerts:
                pole_id = str(alert["pole_id"])
                anomaly_type = str(alert["anomaly_type"])
                severity = str(alert["severity"]).upper()
                ts = str(alert["timestamp"])
                key = (pole_id, anomaly_type)
                self._healthy_streaks[pole_id] = 0

                if key in self._active_by_key:
                    inc = self._incidents[self._active_by_key[key]]
                    prev_sev = str(inc["severity"])
                    inc["last_seen"] = ts
                    inc["alert_count"] = int(inc["alert_count"]) + 1
                    inc["latest_metric"] = round(float(alert["metric_value"]), 3)
                    inc["latest_z_score"] = round(float(alert["z_score"]), 2)
                    inc["message"] = str(alert["message"])
                    inc["duration_sec"] = max(
                        0,
                        int((_parse_ts(ts) - _parse_ts(str(inc["first_seen"]))).total_seconds()),
                    )
                    if _SEVERITY_RANK.get(severity, 0) > _SEVERITY_RANK.get(prev_sev, 0):
                        inc["severity"] = severity
                        changed_events.append(dict(inc))
                        notifications.append((dict(inc), "ESCALATED"))
                else:
                    self._counter += 1
                    inc_id = f"INC-{self._counter:04d}"
                    inc = {
                        "incident_id": inc_id,
                        "pole_id": pole_id,
                        "corridor": str(alert["corridor"]),
                        "anomaly_type": anomaly_type,
                        "severity": severity,
                        "status": "OPEN",
                        "first_seen": ts,
                        "last_seen": ts,
                        "resolved_at": "",
                        "duration_sec": 0,
                        "alert_count": 1,
                        "latest_metric": round(float(alert["metric_value"]), 3),
                        "latest_z_score": round(float(alert["z_score"]), 2),
                        "message": str(alert["message"]),
                    }
                    self._incidents[inc_id] = inc
                    self._active_by_key[key] = inc_id
                    changed_events.append(dict(inc))
                    notifications.append((dict(inc), "OPENED"))

            # 2) Track consecutive healthy readings and auto-resolve recovered incidents
            reading_ts_by_pole = {str(r["pole_id"]): str(r["timestamp"]) for r in readings}
            corridor_latest_ts: Dict[str, str] = {}
            for pole_id, ts in reading_ts_by_pole.items():
                corr = corridor_by_pole[pole_id]
                corridor_latest_ts[corr] = ts
                if pole_id in alerted_poles or pole_id in raw_outage_poles:
                    self._healthy_streaks[pole_id] = 0
                    continue
                streak = self._healthy_streaks.get(pole_id, 0) + 1
                self._healthy_streaks[pole_id] = streak
                if streak >= self.resolve_after_healthy:
                    keys_to_close = [k for k in self._active_by_key if k[0] == pole_id]
                    for key in keys_to_close:
                        inc_id = self._active_by_key.pop(key)
                        inc = self._incidents[inc_id]
                        inc["status"] = "RESOLVED"
                        inc["resolved_at"] = ts
                        inc["duration_sec"] = max(
                            0,
                            int((_parse_ts(ts) - _parse_ts(str(inc["first_seen"]))).total_seconds()),
                        )

            # Track feeder-level recovery per corridor
            for corr, ts in corridor_latest_ts.items():
                feeder_id = f"{corr.upper()}-FEEDER"
                if corr in feeder_corridors:
                    self._healthy_streaks[feeder_id] = 0
                    continue
                corr_poles = [p for p, c in corridor_by_pole.items() if c == corr]
                if corr_poles and all(p not in raw_outage_poles for p in corr_poles):
                    streak = self._healthy_streaks.get(feeder_id, 0) + 1
                    self._healthy_streaks[feeder_id] = streak
                    if streak >= self.resolve_after_healthy:
                        keys_to_close = [k for k in self._active_by_key if k[0] == feeder_id]
                        for key in keys_to_close:
                            inc_id = self._active_by_key.pop(key)
                            inc = self._incidents[inc_id]
                            inc["status"] = "RESOLVED"
                            inc["resolved_at"] = ts
                            inc["duration_sec"] = max(
                                0,
                                int((_parse_ts(ts) - _parse_ts(str(inc["first_seen"]))).total_seconds()),
                            )

            self._prune_if_needed()

        if persist and self.incidents_csv is not None:
            self._persist_csv()

        if self.notifier is not None:
            for inc_snapshot, event_name in notifications:
                self.notifier.notify(inc_snapshot, event=event_name)

        return changed_events

    def acknowledge(self, incident_id: str, persist: bool = True) -> bool:
        """Mark a single active incident as ACKNOWLEDGED."""
        with self._lock:
            inc = self._incidents.get(incident_id)
            if inc is None or inc["status"] == "RESOLVED":
                return False
            inc["status"] = "ACKNOWLEDGED"
        if persist and self.incidents_csv is not None:
            self._persist_csv()
        return True

    def acknowledge_all(self, corridor: Optional[str] = None, persist: bool = True) -> int:
        """Acknowledge all OPEN incidents (optionally scoped to one corridor)."""
        count = 0
        with self._lock:
            for inc_id in self._active_by_key.values():
                inc = self._incidents[inc_id]
                if inc["status"] != "OPEN":
                    continue
                if corridor and corridor != "All Corridors" and inc["corridor"] != corridor:
                    continue
                inc["status"] = "ACKNOWLEDGED"
                count += 1
        if count > 0 and persist and self.incidents_csv is not None:
            self._persist_csv()
        return count

    def list_incidents(
        self,
        corridor: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, object]]:
        """Return incidents sorted newest-first (by last_seen, then incident_id)."""
        status_set = {s.upper() for s in statuses} if statuses else None
        with self._lock:
            items = [
                dict(inc)
                for inc in self._incidents.values()
                if (not corridor or corridor == "All Corridors" or inc["corridor"] == corridor)
                and (status_set is None or str(inc["status"]).upper() in status_set)
            ]
        items.sort(key=lambda r: (str(r["last_seen"]), str(r["incident_id"])), reverse=True)
        return items

    def active_pole_severities(
        self,
        pole_corridors: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Return highest active incident severity per pole_id.

        When `pole_corridors` is provided, corridor-wide feeder outages are
        projected onto every pole belonging to that corridor.
        """
        result: Dict[str, str] = {}
        with self._lock:
            for inc_id in self._active_by_key.values():
                inc = self._incidents[inc_id]
                pole_id = str(inc["pole_id"])
                sev = str(inc["severity"])
                targets = [pole_id]
                if pole_corridors and pole_id.endswith("-FEEDER"):
                    corr = str(inc["corridor"])
                    targets.extend([p for p, c in pole_corridors.items() if c == corr])
                for target in targets:
                    if target not in result or _SEVERITY_RANK.get(sev, 0) > _SEVERITY_RANK.get(result[target], 0):
                        result[target] = sev
        return result

    def _prune_if_needed(self) -> None:
        if len(self._incidents) <= self.max_incidents:
            return
        resolved = [
            inc_id
            for inc_id, inc in self._incidents.items()
            if inc["status"] == "RESOLVED"
        ]
        resolved.sort()
        excess = len(self._incidents) - self.max_incidents
        for inc_id in resolved[:excess]:
            self._incidents.pop(inc_id, None)

    def _persist_csv(self) -> None:
        if self.incidents_csv is None:
            return
        with self._lock:
            rows = sorted(
                self._incidents.values(),
                key=lambda r: (str(r["last_seen"]), str(r["incident_id"])),
                reverse=True,
            )
            self.incidents_csv.parent.mkdir(parents=True, exist_ok=True)
            with self.incidents_csv.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=INCIDENT_FIELDS)
                writer.writeheader()
                for row in rows:
                    writer.writerow({field: row[field] for field in INCIDENT_FIELDS})
