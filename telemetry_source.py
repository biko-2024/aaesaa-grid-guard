"""Pluggable telemetry ingestion adapters for AAESAA Smart Pole Grid Guard.

Defines a small TelemetrySource protocol so the detector and dashboard stay
decoupled from how meter readings arrive. Swap SimulatedTelemetrySource for
CsvReplayTelemetrySource or a live MQTT/LoRaWAN collector feeding
PushIngestBuffer without modifying anomaly detection or UI code.
"""

from __future__ import annotations

import csv
import threading
from collections import deque
from pathlib import Path
from typing import Deque, Dict, List, Optional, Protocol, Sequence

from telemetry_simulator import (
    TELEMETRY_FIELDS,
    PoleConfig,
    SmartPoleSimulator,
    default_pole_fleet,
)


def validate_reading(raw: Dict[str, object]) -> Dict[str, object]:
    """Validate and normalize an incoming smart-pole telemetry dictionary."""
    missing = [field for field in TELEMETRY_FIELDS if field not in raw]
    if missing:
        raise ValueError(f"Telemetry reading missing required field(s): {', '.join(missing)}")

    return {
        "timestamp": str(raw["timestamp"]),
        "pole_id": str(raw["pole_id"]),
        "corridor": str(raw["corridor"]),
        "voltage_v": round(float(raw["voltage_v"]), 2),
        "current_a": round(float(raw["current_a"]), 3),
        "power_factor": round(float(raw["power_factor"]), 3),
        "load_kw": round(float(raw["load_kw"]), 3),
    }


class TelemetrySource(Protocol):
    """Minimal contract any smart-pole telemetry collector must implement."""

    @property
    def source_name(self) -> str:
        ...

    def get_poles(self) -> List[PoleConfig]:
        ...

    def read_batch(self, persist: bool = True) -> List[Dict[str, object]]:
        ...


class SimulatedTelemetrySource:
    """Adapter wrapping SmartPoleSimulator behind the TelemetrySource contract."""

    def __init__(self, simulator: Optional[SmartPoleSimulator] = None) -> None:
        self.simulator = simulator if simulator is not None else SmartPoleSimulator()

    @property
    def source_name(self) -> str:
        return "synthetic-simulator"

    def get_poles(self) -> List[PoleConfig]:
        return list(self.simulator.poles)

    def read_batch(self, persist: bool = True) -> List[Dict[str, object]]:
        return self.simulator.step(persist=persist)


class CsvReplayTelemetrySource:
    """Replay recorded meter CSV files batch-by-batch grouped by timestamp.

    Useful for validating the detector against exported field logs from
    AAESAA smart-meter gateways without requiring live brokers or drivers.
    """

    def __init__(
        self,
        csv_path: Path | str,
        poles: Optional[Sequence[PoleConfig]] = None,
        loop: bool = False,
    ) -> None:
        self.csv_path = Path(csv_path)
        self._poles = list(poles) if poles is not None else default_pole_fleet()
        self.loop = loop
        self._batches: List[List[Dict[str, object]]] = self._load_batches()
        self._cursor = 0

    @property
    def source_name(self) -> str:
        return f"csv-replay:{self.csv_path.name}"

    def _load_batches(self) -> List[List[Dict[str, object]]]:
        if not self.csv_path.exists():
            raise FileNotFoundError(f"Telemetry replay CSV not found: {self.csv_path}")
        grouped: Dict[str, List[Dict[str, object]]] = {}
        with self.csv_path.open("r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                clean = validate_reading(row)
                grouped.setdefault(clean["timestamp"], []).append(clean)
        return [grouped[ts] for ts in sorted(grouped)]

    def get_poles(self) -> List[PoleConfig]:
        return list(self._poles)

    def read_batch(self, persist: bool = False) -> List[Dict[str, object]]:
        del persist  # Replay source reads pre-recorded data
        if not self._batches:
            return []
        if self._cursor >= len(self._batches):
            if not self.loop:
                return []
            self._cursor = 0
        batch = self._batches[self._cursor]
        self._cursor += 1
        return [dict(row) for row in batch]


class PushIngestBuffer:
    """Thread-safe buffer for external MQTT, LoRaWAN, or HTTP meter webhooks.

    An external subscriber calls `push(...)` as frames arrive, and the
    monitoring loop calls `read_batch()` on each poll cycle.
    """

    def __init__(
        self,
        poles: Optional[Sequence[PoleConfig]] = None,
        max_buffer: int = 1000,
    ) -> None:
        self._poles = list(poles) if poles is not None else default_pole_fleet()
        self._queue: Deque[Dict[str, object]] = deque(maxlen=max_buffer)
        self._lock = threading.Lock()

    @property
    def source_name(self) -> str:
        return "push-ingest-buffer"

    def get_poles(self) -> List[PoleConfig]:
        return list(self._poles)

    def push(self, raw_reading: Dict[str, object]) -> None:
        clean = validate_reading(raw_reading)
        with self._lock:
            self._queue.append(clean)

    def read_batch(self, persist: bool = True) -> List[Dict[str, object]]:
        del persist
        with self._lock:
            batch = list(self._queue)
            self._queue.clear()
        return batch
