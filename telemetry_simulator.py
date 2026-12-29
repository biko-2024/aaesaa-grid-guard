"""Synthetic smart streetlight telemetry simulator for Addis Ababa corridors.

Simulates 12 grid-powered (AC 220V nominal) smart streetlight poles distributed
across four corridors managed under AAESAA operations:
Piassa, Bole-Estifanos, 4-Kilo, and Mexico.

Each pole carries a 2x80W LED luminaire load (~0.16 kW nominal) and selected
poles also carry an optional 11kW EV charger load. Readings are appended to
telemetry.csv with no external database or packet-capture driver required.
"""

from __future__ import annotations

import argparse
import csv
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TELEMETRY_CSV = BASE_DIR / "telemetry.csv"

TELEMETRY_FIELDS = [
    "timestamp",
    "pole_id",
    "corridor",
    "voltage_v",
    "current_a",
    "power_factor",
    "load_kw",
]

CORRIDORS = ["Piassa", "Bole-Estifanos", "4-Kilo", "Mexico"]

SCENARIO_LABELS = {
    "normal": "Normal Operation",
    "voltage_sag_surge": "Voltage Sag/Surge",
    "voltage_surge": "Voltage Surge",
    "voltage_sag": "Voltage Sag",
    "cable_cut": "Cable Cut / Outage",
    "feeder_outage": "Feeder / Corridor Outage",
    "overload": "Overload / Power Theft Spike",
    "low_pf": "Low Power Factor",
}


@dataclass(frozen=True)
class PoleConfig:
    """Static electrical and geographic configuration for a smart streetlight pole."""

    pole_id: str
    corridor: str
    has_ev_charger: bool
    latitude: float = 9.0200
    longitude: float = 38.7580
    led_load_kw: float = 0.16  # 2 x 80W LED luminaires
    controller_kw: float = 0.015  # Smart meter + comms node
    ev_nominal_kw: float = 0.0
    nominal_voltage_v: float = 220.0
    nominal_pf: float = 0.95


def default_pole_fleet() -> List[PoleConfig]:
    """Return the default 12-pole Addis Ababa smart corridor fleet."""
    return [
        # Piassa (historic commercial corridor)
        PoleConfig("AA-PIA-01", "Piassa", False, latitude=9.0352, longitude=38.7510, nominal_pf=0.95),
        PoleConfig("AA-PIA-02", "Piassa", True, latitude=9.0338, longitude=38.7524, ev_nominal_kw=7.2, nominal_pf=0.94),
        PoleConfig("AA-PIA-03", "Piassa", False, latitude=9.0324, longitude=38.7536, nominal_pf=0.96),
        # Bole-Estifanos (high-traffic arterial + EV hubs)
        PoleConfig("AA-BOL-01", "Bole-Estifanos", True, latitude=9.0114, longitude=38.7658, ev_nominal_kw=8.8, nominal_pf=0.95),
        PoleConfig("AA-BOL-02", "Bole-Estifanos", False, latitude=9.0086, longitude=38.7712, nominal_pf=0.95),
        PoleConfig("AA-BOL-03", "Bole-Estifanos", True, latitude=9.0052, longitude=38.7764, ev_nominal_kw=9.4, nominal_pf=0.94),
        # 4-Kilo (university & institutional corridor)
        PoleConfig("AA-4KL-01", "4-Kilo", False, latitude=9.0330, longitude=38.7624, nominal_pf=0.96),
        PoleConfig("AA-4KL-02", "4-Kilo", True, latitude=9.0356, longitude=38.7634, ev_nominal_kw=6.6, nominal_pf=0.95),
        PoleConfig("AA-4KL-03", "4-Kilo", False, latitude=9.0380, longitude=38.7644, nominal_pf=0.95),
        # Mexico (transit hub & roundabout corridor)
        PoleConfig("AA-MEX-01", "Mexico", True, latitude=9.0102, longitude=38.7428, ev_nominal_kw=7.8, nominal_pf=0.94),
        PoleConfig("AA-MEX-02", "Mexico", False, latitude=9.0106, longitude=38.7460, nominal_pf=0.95),
        PoleConfig("AA-MEX-03", "Mexico", False, latitude=9.0112, longitude=38.7490, nominal_pf=0.96),
    ]


def get_pole_metadata(poles: Optional[Sequence[PoleConfig]] = None) -> Dict[str, PoleConfig]:
    """Return a pole_id -> PoleConfig lookup dictionary."""
    fleet = poles if poles is not None else default_pole_fleet()
    return {pole.pole_id: pole for pole in fleet}


class SmartPoleSimulator:
    """Thread-safe telemetry generator with controllable grid fault injection."""

    def __init__(
        self,
        csv_path: Optional[Path | str] = DEFAULT_TELEMETRY_CSV,
        poles: Optional[Sequence[PoleConfig]] = None,
        seed: Optional[int] = None,
        max_rows: int = 2400,
    ) -> None:
        self.csv_path = Path(csv_path) if csv_path is not None else None
        self.poles: List[PoleConfig] = list(poles) if poles is not None else default_pole_fleet()
        self.max_rows = max_rows
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self._scenario: str = "normal"
        self._target_corridor: Optional[str] = None
        self._target_poles: Optional[set[str]] = None
        self._step_index: int = 0
        # Default fault subset keeps visuals realistic (subset of poles hit per corridor)
        self._fault_poles_by_corridor: Dict[str, str] = {
            "Piassa": "AA-PIA-02",
            "Bole-Estifanos": "AA-BOL-01",
            "4-Kilo": "AA-4KL-02",
            "Mexico": "AA-MEX-01",
        }

    @property
    def scenario(self) -> str:
        with self._lock:
            return self._scenario

    @property
    def scenario_label(self) -> str:
        with self._lock:
            return SCENARIO_LABELS.get(self._scenario, self._scenario)

    @property
    def target_corridor(self) -> Optional[str]:
        with self._lock:
            return self._target_corridor

    @property
    def target_poles(self) -> Optional[List[str]]:
        with self._lock:
            return sorted(self._target_poles) if self._target_poles else None

    def set_scenario(
        self,
        scenario: str,
        corridor: Optional[str] = None,
        target_poles: Optional[Sequence[str]] = None,
    ) -> None:
        """Activate a fault or normal scenario across all or selected poles."""
        normalized = scenario.strip().lower()
        aliases = {
            "normal operation": "normal",
            "normal": "normal",
            "voltage sag/surge": "voltage_sag_surge",
            "voltage_sag_surge": "voltage_sag_surge",
            "voltage surge": "voltage_surge",
            "voltage_surge": "voltage_surge",
            "voltage sag": "voltage_sag",
            "voltage_sag": "voltage_sag",
            "cable cut": "cable_cut",
            "cable cut / outage": "cable_cut",
            "outage": "cable_cut",
            "cable_cut": "cable_cut",
            "feeder outage": "feeder_outage",
            "feeder_outage": "feeder_outage",
            "corridor outage": "feeder_outage",
            "overload": "overload",
            "overload / power theft spike": "overload",
            "power theft": "overload",
            "theft": "overload",
            "low_pf": "low_pf",
            "low power factor": "low_pf",
        }
        if normalized not in aliases:
            valid = ", ".join(sorted(SCENARIO_LABELS))
            raise ValueError(f"Unknown scenario '{scenario}'. Valid options: {valid}")

        with self._lock:
            self._scenario = aliases[normalized]
            self._target_corridor = None if corridor in (None, "", "All", "All Corridors") else corridor
            self._target_poles = set(target_poles) if target_poles else None

    def _is_targeted(self, pole: PoleConfig) -> bool:
        if self._scenario == "normal":
            return False
        if self._target_poles is not None:
            return pole.pole_id in self._target_poles
        if self._target_corridor is not None and pole.corridor != self._target_corridor:
            return False
        if self._scenario == "feeder_outage":
            # Corridor-wide feeder trip hits EVERY pole in the target corridor
            if self._target_corridor is not None:
                return pole.corridor == self._target_corridor
            return pole.corridor == "Bole-Estifanos"
        # For realistic feeder behavior, impact one designated pole per corridor
        # during surge/sag/cut/overload unless explicit target_poles are passed.
        return pole.pole_id == self._fault_poles_by_corridor.get(pole.corridor)

    def _generate_pole_reading(self, pole: PoleConfig, timestamp_str: str) -> Dict[str, object]:
        # Baseline AC 220V nominal reading with minor grid ripple
        voltage_v = pole.nominal_voltage_v + self._rng.gauss(0.0, 2.2)
        base_load = pole.led_load_kw + pole.controller_kw
        if pole.has_ev_charger:
            load_kw = base_load + pole.ev_nominal_kw + self._rng.gauss(0.0, 0.14)
        else:
            load_kw = base_load + self._rng.gauss(0.0, 0.008)
        power_factor = max(0.90, min(0.99, pole.nominal_pf + self._rng.gauss(0.0, 0.012)))
        ground_truth = "normal"

        if self._is_targeted(pole):
            if self._scenario == "voltage_surge":
                voltage_v = self._rng.uniform(252.0, 276.0)
                ground_truth = "Voltage Sag/Surge"
            elif self._scenario == "voltage_sag":
                voltage_v = self._rng.uniform(158.0, 184.0)
                ground_truth = "Voltage Sag/Surge"
            elif self._scenario == "voltage_sag_surge":
                if self._step_index % 2 == 0:
                    voltage_v = self._rng.uniform(252.0, 276.0)
                else:
                    voltage_v = self._rng.uniform(158.0, 184.0)
                ground_truth = "Voltage Sag/Surge"
            elif self._scenario in ("cable_cut", "feeder_outage"):
                voltage_v = 0.0
                load_kw = 0.0
                power_factor = 0.0
                ground_truth = "Sudden Outage / Cable Cut"
            elif self._scenario == "overload":
                if pole.has_ev_charger:
                    # Above 11kW EV charger rating + LED load (illegal tap / overload)
                    load_kw = self._rng.uniform(13.6, 17.4)
                else:
                    # Unmetered illegal tap wired onto a streetlight-only pole
                    load_kw = self._rng.uniform(3.2, 6.2)
                power_factor = self._rng.uniform(0.81, 0.88)
                ground_truth = "Overload Spike"
            elif self._scenario == "low_pf":
                power_factor = self._rng.uniform(0.54, 0.72)
                ground_truth = "Low Power Factor"

        voltage_v = max(0.0, round(voltage_v, 2))
        load_kw = max(0.0, round(load_kw, 3))
        power_factor = round(power_factor, 3)

        if voltage_v < 1.0 or load_kw <= 0.0 or power_factor <= 0.0:
            current_a = 0.0
        else:
            current_a = round((load_kw * 1000.0) / (voltage_v * power_factor), 3)

        return {
            "timestamp": timestamp_str,
            "pole_id": pole.pole_id,
            "corridor": pole.corridor,
            "voltage_v": voltage_v,
            "current_a": current_a,
            "power_factor": power_factor,
            "load_kw": load_kw,
            "_scenario_label": ground_truth,
        }

    def step(
        self,
        timestamp: Optional[datetime] = None,
        persist: bool = True,
        include_ground_truth: bool = False,
    ) -> List[Dict[str, object]]:
        """Generate one telemetry snapshot for all 12 poles."""
        ts = timestamp or datetime.now()
        ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            readings = [self._generate_pole_reading(pole, ts_str) for pole in self.poles]
            self._step_index += 1

        if persist and self.csv_path is not None:
            self.write_readings(readings)

        if include_ground_truth:
            return readings

        return [{k: r[k] for k in TELEMETRY_FIELDS} for r in readings]

    def reset_csv(self) -> None:
        """Truncate telemetry.csv and write a fresh header row."""
        if self.csv_path is None:
            return
        with self._lock:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=TELEMETRY_FIELDS)
                writer.writeheader()

    def write_readings(self, readings: Sequence[Dict[str, object]]) -> None:
        """Append telemetry readings to CSV safely on Windows."""
        if self.csv_path is None or not readings:
            return
        with self._lock:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            needs_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
            with self.csv_path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=TELEMETRY_FIELDS)
                if needs_header:
                    writer.writeheader()
                for row in readings:
                    writer.writerow({field: row[field] for field in TELEMETRY_FIELDS})

            # Keep file size bounded during extended live demos
            if self.max_rows > 0:
                self._trim_csv_if_needed()

    def _trim_csv_if_needed(self) -> None:
        if self.csv_path is None or not self.csv_path.exists():
            return
        with self.csv_path.open("r", newline="", encoding="utf-8") as fh:
            lines = fh.readlines()
        # Header + max_rows
        if len(lines) > self.max_rows + 1:
            header = lines[0]
            keep = lines[-self.max_rows :]
            with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
                fh.write(header)
                fh.writelines(keep)

    def seed_history(self, steps: int = 20, step_seconds: int = 3) -> List[Dict[str, object]]:
        """Populate recent baseline history so dashboard charts start warm."""
        prev_scenario = self.scenario
        self.set_scenario("normal")
        self.reset_csv()
        start = datetime.now() - timedelta(seconds=steps * step_seconds)
        all_rows: List[Dict[str, object]] = []
        for idx in range(steps):
            ts = start + timedelta(seconds=idx * step_seconds)
            all_rows.extend(self.step(timestamp=ts, persist=True))
        self.set_scenario(prev_scenario)
        return all_rows


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate AAESAA smart streetlight telemetry snapshots to CSV."
    )
    parser.add_argument("--steps", type=int, default=10, help="Number of snapshots to emit.")
    parser.add_argument(
        "--interval", type=float, default=0.0, help="Seconds to sleep between snapshots."
    )
    parser.add_argument(
        "--scenario",
        type=str,
        default="normal",
        help="Scenario: normal, voltage_sag_surge, voltage_surge, voltage_sag, cable_cut, overload.",
    )
    parser.add_argument(
        "--corridor",
        type=str,
        default=None,
        help="Optional corridor filter (Piassa, Bole-Estifanos, 4-Kilo, Mexico).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_TELEMETRY_CSV,
        help="Destination CSV file path.",
    )
    parser.add_argument("--reset", action="store_true", help="Reset CSV before emitting rows.")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    sim = SmartPoleSimulator(csv_path=args.output)
    if args.reset:
        sim.reset_csv()
    sim.set_scenario(args.scenario, corridor=args.corridor)
    print(f"Simulating {args.steps} steps ({sim.scenario_label}) -> {args.output}")
    for i in range(args.steps):
        sim.step(persist=True)
        if args.interval > 0 and i < args.steps - 1:
            time.sleep(args.interval)
    print("Done.")


if __name__ == "__main__":
    main()
