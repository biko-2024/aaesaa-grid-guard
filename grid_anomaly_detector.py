"""Sliding-window + Welford Z-score anomaly detector for smart streetlight grids.

Combines deterministic power-engineering thresholds with adaptive per-pole
Welford rolling statistics (HybridAnomalyDetector) to detect:
  - Sudden Outage / Cable Cut
  - Voltage Sag/Surge
  - Overload Spike
  - Low Power Factor

Alerts are written to alerts.csv with no external database dependency.
"""

from __future__ import annotations

import csv
import math
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ALERTS_CSV = BASE_DIR / "alerts.csv"

ALERT_FIELDS = [
    "timestamp",
    "pole_id",
    "corridor",
    "anomaly_type",
    "severity",
    "metric_value",
    "z_score",
    "message",
]


@dataclass
class SlidingWelford:
    """Sliding-window Welford online mean/variance estimator.

    Uses Welford's single-pass update algorithm while maintaining a fixed-size
    deque so historical variance adapts cleanly without floating-point drift.
    """

    window_size: int = 30
    values: Deque[float] = field(init=False)
    n: int = field(default=0, init=False)
    mean: float = field(default=0.0, init=False)
    m2: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.values = deque(maxlen=self.window_size)

    def update(self, x: float) -> None:
        """Add a healthy observation and update mean/M2."""
        if len(self.values) < self.window_size:
            self.values.append(x)
            self.n += 1
            delta = x - self.mean
            self.mean += delta / self.n
            delta2 = x - self.mean
            self.m2 += delta * delta2
        else:
            # Slide window and recompute via Welford pass to avoid cancellation drift
            self.values.append(x)
            self.n = 0
            self.mean = 0.0
            self.m2 = 0.0
            for v in self.values:
                self.n += 1
                delta = v - self.mean
                self.mean += delta / self.n
                delta2 = v - self.mean
                self.m2 += delta * delta2

    @property
    def variance(self) -> float:
        if self.n < 2:
            return 0.0
        return max(0.0, self.m2 / (self.n - 1))

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)

    def z_score(self, x: float, min_std: float = 1e-3) -> float:
        """Return signed Z-score against the current baseline."""
        if self.n < 2:
            return 0.0
        scale = max(self.std, min_std)
        return (x - self.mean) / scale


@dataclass
class _PoleState:
    voltage: SlidingWelford
    load_kw: SlidingWelford
    current_a: SlidingWelford
    power_factor: SlidingWelford
    last_healthy_load_kw: float = 0.0
    last_healthy_current_a: float = 0.0


class HybridAnomalyDetector:
    """Hybrid rule-based + Welford Z-score anomaly detector for grid telemetry.

    Healthy readings continuously update per-pole sliding baselines. Detected
    fault readings are excluded from baseline updates so sustained faults
    cannot mask themselves by dragging the mean toward the fault state.
    """

    def __init__(
        self,
        alerts_csv: Optional[Path | str] = DEFAULT_ALERTS_CSV,
        window_size: int = 30,
        min_samples: int = 5,
        z_threshold: float = 3.5,
        nominal_voltage_v: float = 220.0,
        voltage_sag_limit_v: float = 198.0,   # -10% of 220V
        voltage_surge_limit_v: float = 242.0, # +10% of 220V
        min_power_factor: float = 0.80,
        max_pole_load_kw: float = 11.8,       # 11kW EV charger + 2x80W LED + margin
        max_alerts: int = 1000,
    ) -> None:
        self.alerts_csv = Path(alerts_csv) if alerts_csv is not None else None
        self.window_size = window_size
        self.min_samples = min_samples
        self.z_threshold = z_threshold
        self.nominal_voltage_v = nominal_voltage_v
        self.voltage_sag_limit_v = voltage_sag_limit_v
        self.voltage_surge_limit_v = voltage_surge_limit_v
        self.min_power_factor = min_power_factor
        self.max_pole_load_kw = max_pole_load_kw
        self.max_alerts = max_alerts
        self._states: Dict[str, _PoleState] = {}
        self._lock = threading.Lock()

    def _get_state(self, pole_id: str) -> _PoleState:
        state = self._states.get(pole_id)
        if state is None:
            state = _PoleState(
                voltage=SlidingWelford(self.window_size),
                load_kw=SlidingWelford(self.window_size),
                current_a=SlidingWelford(self.window_size),
                power_factor=SlidingWelford(self.window_size),
            )
            self._states[pole_id] = state
        return state

    def reset_state(self) -> None:
        """Clear all per-pole statistical windows."""
        with self._lock:
            self._states.clear()

    def get_pole_baseline(self, pole_id: str) -> Optional[Dict[str, object]]:
        """Return live Welford rolling baseline statistics for a pole."""
        with self._lock:
            state = self._states.get(pole_id)
            if state is None:
                return None
            return {
                "pole_id": pole_id,
                "samples": state.voltage.n,
                "window_size": self.window_size,
                "z_threshold": self.z_threshold,
                "voltage_mean": round(state.voltage.mean, 2),
                "voltage_std": round(state.voltage.std, 2),
                "load_mean": round(state.load_kw.mean, 3),
                "load_std": round(state.load_kw.std, 3),
                "current_mean": round(state.current_a.mean, 3),
                "current_std": round(state.current_a.std, 3),
                "pf_mean": round(state.power_factor.mean, 3),
                "pf_std": round(state.power_factor.std, 3),
            }

    def reset_alerts_csv(self) -> None:
        """Truncate alerts.csv and write a fresh header row."""
        if self.alerts_csv is None:
            return
        with self._lock:
            self.alerts_csv.parent.mkdir(parents=True, exist_ok=True)
            with self.alerts_csv.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=ALERT_FIELDS)
                writer.writeheader()

    def evaluate_reading(
        self,
        reading: Dict[str, object],
        persist: bool = True,
    ) -> Optional[Dict[str, object]]:
        """Evaluate a single pole telemetry reading and return an alert dict if anomalous."""
        timestamp = str(reading["timestamp"])
        pole_id = str(reading["pole_id"])
        corridor = str(reading["corridor"])
        voltage_v = float(reading["voltage_v"])
        current_a = float(reading["current_a"])
        power_factor = float(reading["power_factor"])
        load_kw = float(reading["load_kw"])

        with self._lock:
            state = self._get_state(pole_id)
            warm = state.voltage.n >= self.min_samples

            v_z = state.voltage.z_score(voltage_v, min_std=1.5) if warm else 0.0
            l_z = state.load_kw.z_score(load_kw, min_std=0.05) if warm else 0.0
            pf_z = state.power_factor.z_score(power_factor, min_std=0.02) if warm else 0.0

            alert: Optional[Dict[str, object]] = None

            # 1) Sudden Outage / Cable Cut (highest priority)
            is_zero_draw = current_a <= 0.05 or load_kw <= 0.01
            is_voltage_lost = voltage_v < 20.0
            if is_voltage_lost or (is_zero_draw and (state.last_healthy_current_a > 0.1 or not warm)):
                z_val = state.current_a.z_score(current_a, min_std=0.1) if warm else 0.0
                if is_voltage_lost and abs(z_val) < 0.1:
                    z_val = v_z
                alert = {
                    "timestamp": timestamp,
                    "pole_id": pole_id,
                    "corridor": corridor,
                    "anomaly_type": "Sudden Outage / Cable Cut",
                    "severity": "CRITICAL",
                    "metric_value": round(current_a, 3),
                    "z_score": round(z_val, 2),
                    "message": (
                        f"Cable cut or feeder outage on {pole_id} ({corridor}): "
                        f"I={current_a:.2f}A, V={voltage_v:.1f}V"
                    ),
                }

            # 2) Voltage Sag / Surge
            elif (
                voltage_v < self.voltage_sag_limit_v
                or voltage_v > self.voltage_surge_limit_v
                or (warm and abs(v_z) >= self.z_threshold and abs(voltage_v - self.nominal_voltage_v) > 12.0)
            ):
                direction = "surge" if voltage_v > self.nominal_voltage_v else "sag"
                severity = "CRITICAL" if (voltage_v < 175.0 or voltage_v > 260.0) else "HIGH"
                alert = {
                    "timestamp": timestamp,
                    "pole_id": pole_id,
                    "corridor": corridor,
                    "anomaly_type": "Voltage Sag/Surge",
                    "severity": severity,
                    "metric_value": round(voltage_v, 2),
                    "z_score": round(v_z, 2),
                    "message": (
                        f"Voltage {direction} detected on {pole_id} ({corridor}): "
                        f"{voltage_v:.1f}V (nominal {self.nominal_voltage_v:.0f}V, z={v_z:.2f})"
                    ),
                }

            # 3) Overload / Power Theft Spike
            elif (
                load_kw > self.max_pole_load_kw
                or (
                    warm
                    and l_z >= self.z_threshold
                    and load_kw > max(state.load_kw.mean * 1.35, state.load_kw.mean + 1.0)
                )
            ):
                severity = (
                    "CRITICAL"
                    if (load_kw > 14.5 or (warm and load_kw > state.load_kw.mean + 4.0 and state.load_kw.mean < 1.0))
                    else "HIGH"
                )
                alert = {
                    "timestamp": timestamp,
                    "pole_id": pole_id,
                    "corridor": corridor,
                    "anomaly_type": "Overload Spike",
                    "severity": severity,
                    "metric_value": round(load_kw, 3),
                    "z_score": round(l_z, 2),
                    "message": (
                        f"Overload/theft spike on {pole_id} ({corridor}): "
                        f"{load_kw:.2f}kW / {current_a:.2f}A (baseline {state.load_kw.mean:.2f}kW, z={l_z:.2f})"
                    ),
                }

            # 4) Low Power Factor (only on energized, non-overloaded poles)
            elif (
                0.05 < power_factor < self.min_power_factor
                or (warm and pf_z <= -self.z_threshold and power_factor < 0.85)
            ):
                severity = "HIGH" if power_factor < 0.65 else "MEDIUM"
                alert = {
                    "timestamp": timestamp,
                    "pole_id": pole_id,
                    "corridor": corridor,
                    "anomaly_type": "Low Power Factor",
                    "severity": severity,
                    "metric_value": round(power_factor, 3),
                    "z_score": round(pf_z, 2),
                    "message": (
                        f"Low power factor on {pole_id} ({corridor}): "
                        f"PF={power_factor:.2f} (threshold {self.min_power_factor:.2f}, z={pf_z:.2f})"
                    ),
                }

            # Protect baseline from poisoning: only update Welford state on healthy readings
            if alert is None:
                state.voltage.update(voltage_v)
                state.load_kw.update(load_kw)
                state.current_a.update(current_a)
                state.power_factor.update(power_factor)
                state.last_healthy_load_kw = load_kw
                state.last_healthy_current_a = current_a

        if alert is not None and persist and self.alerts_csv is not None:
            self._write_alerts([alert])

        return alert

    def process_batch(
        self,
        readings: Sequence[Dict[str, object]],
        persist: bool = True,
    ) -> List[Dict[str, object]]:
        """Evaluate a batch of telemetry readings and persist generated alerts."""
        alerts: List[Dict[str, object]] = []
        for reading in readings:
            alert = self.evaluate_reading(reading, persist=False)
            if alert is not None:
                alerts.append(alert)
        if alerts and persist and self.alerts_csv is not None:
            self._write_alerts(alerts)
        return alerts

    def _write_alerts(self, alerts: Sequence[Dict[str, object]]) -> None:
        if self.alerts_csv is None or not alerts:
            return
        with self._lock:
            self.alerts_csv.parent.mkdir(parents=True, exist_ok=True)
            needs_header = not self.alerts_csv.exists() or self.alerts_csv.stat().st_size == 0
            with self.alerts_csv.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=ALERT_FIELDS)
                if needs_header:
                    writer.writeheader()
                for alert in alerts:
                    writer.writerow({field: alert[field] for field in ALERT_FIELDS})

            if self.max_alerts > 0:
                self._trim_alerts_if_needed()

    def _trim_alerts_if_needed(self) -> None:
        if self.alerts_csv is None or not self.alerts_csv.exists():
            return
        with self.alerts_csv.open("r", newline="", encoding="utf-8") as fh:
            lines = fh.readlines()
        if len(lines) > self.max_alerts + 1:
            header = lines[0]
            keep = lines[-self.max_alerts :]
            with self.alerts_csv.open("w", newline="", encoding="utf-8") as fh:
                fh.write(header)
                fh.writelines(keep)
