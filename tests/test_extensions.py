"""Unit tests for IncidentManager, TelemetrySource adapters, and AlertNotifier."""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from grid_anomaly_detector import HybridAnomalyDetector
from incident_manager import INCIDENT_FIELDS, IncidentManager
from notifier import AlertNotifier, format_incident_message
from telemetry_simulator import TELEMETRY_FIELDS, SmartPoleSimulator, get_pole_metadata
from telemetry_source import (
    CsvReplayTelemetrySource,
    PushIngestBuffer,
    SimulatedTelemetrySource,
    validate_reading,
)


class TestIncidentManagerAndNotifier(unittest.TestCase):
    def test_deduplicates_repeated_alerts_and_auto_resolves(self) -> None:
        notifier = AlertNotifier(enabled=False, min_severity="CRITICAL")
        with tempfile.TemporaryDirectory() as tmpdir:
            inc_csv = Path(tmpdir) / "incidents.csv"
            mgr = IncidentManager(incidents_csv=inc_csv, resolve_after_healthy=2, notifier=notifier)
            sim = SmartPoleSimulator(csv_path=None, seed=11)
            det = HybridAnomalyDetector(alerts_csv=None)

            t = datetime(2026, 12, 29, 15, 0, 0)
            sim.set_scenario("normal")
            for i in range(8):
                rows = sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False)
                det.process_batch(rows, persist=False)

            # Inject cable cut on Piassa only for 4 consecutive ticks
            sim.set_scenario("cable_cut", corridor="Piassa")
            for i in range(8, 12):
                rows = sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False)
                alerts = det.process_batch(rows, persist=False)
                mgr.process_cycle(rows, alerts, persist=True)

            incidents = mgr.list_incidents(corridor="Piassa")
            self.assertEqual(len(incidents), 1)
            self.assertEqual(incidents[0]["status"], "OPEN")
            self.assertEqual(incidents[0]["alert_count"], 4)
            self.assertEqual(incidents[0]["duration_sec"], 9)
            # Notifier recorded only 1 notification for the opened incident (no spam)
            self.assertEqual(len(notifier.history), 1)
            self.assertIn("INC-0001", notifier.history[0])

            # Acknowledge works
            self.assertTrue(mgr.acknowledge(incidents[0]["incident_id"]))
            self.assertEqual(mgr.list_incidents()[0]["status"], "ACKNOWLEDGED")

            # Two healthy ticks auto-resolve the incident
            sim.set_scenario("normal")
            for i in range(12, 14):
                rows = sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False)
                alerts = det.process_batch(rows, persist=False)
                mgr.process_cycle(rows, alerts, persist=True)

            resolved = mgr.list_incidents(corridor="Piassa")[0]
            self.assertEqual(resolved["status"], "RESOLVED")
            self.assertNotEqual(resolved["resolved_at"], "")

            with inc_csv.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                self.assertEqual(reader.fieldnames, INCIDENT_FIELDS)
                self.assertEqual(len(list(reader)), 1)

    def test_notifier_respects_min_severity_and_stays_offline_when_disabled(self) -> None:
        notifier = AlertNotifier(enabled=False, min_severity="CRITICAL")
        sample = {
            "incident_id": "INC-0002",
            "pole_id": "AA-MEX-02",
            "corridor": "Mexico",
            "anomaly_type": "Low Power Factor",
            "severity": "MEDIUM",
            "latest_metric": 0.65,
            "latest_z_score": -4.2,
            "message": "PF degraded",
        }
        self.assertFalse(notifier.notify(sample))
        self.assertEqual(len(notifier.history), 0)
        self.assertIn("INC-0002", format_incident_message(sample))


class TestTelemetrySources(unittest.TestCase):
    def test_pole_metadata_includes_addis_coordinates(self) -> None:
        meta = get_pole_metadata()
        self.assertEqual(len(meta), 12)
        for pole in meta.values():
            self.assertTrue(8.98 <= pole.latitude <= 9.08, f"Unexpected lat on {pole.pole_id}")
            self.assertTrue(38.70 <= pole.longitude <= 38.82, f"Unexpected lon on {pole.pole_id}")

    def test_simulated_source_and_csv_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tel_csv = Path(tmpdir) / "replay.csv"
            sim = SmartPoleSimulator(csv_path=tel_csv, seed=5)
            src = SimulatedTelemetrySource(sim)
            t = datetime(2026, 12, 29, 16, 0, 0)
            sim.step(timestamp=t, persist=True)
            sim.step(timestamp=t + timedelta(seconds=3), persist=True)
            self.assertEqual(len(src.get_poles()), 12)

            replay = CsvReplayTelemetrySource(tel_csv)
            batch1 = replay.read_batch()
            batch2 = replay.read_batch()
            batch3 = replay.read_batch()
            self.assertEqual(len(batch1), 12)
            self.assertEqual(len(batch2), 12)
            self.assertEqual(batch3, [])

    def test_push_ingest_buffer_validates_fields(self) -> None:
        buf = PushIngestBuffer()
        with self.assertRaises(ValueError):
            validate_reading({"pole_id": "AA-PIA-01"})

        buf.push(
            {
                "timestamp": "2026-12-29 16:00:00",
                "pole_id": "AA-PIA-01",
                "corridor": "Piassa",
                "voltage_v": "221.4",
                "current_a": "0.84",
                "power_factor": "0.95",
                "load_kw": "0.177",
            }
        )
        batch = buf.read_batch()
        self.assertEqual(len(batch), 1)
        self.assertEqual(set(batch[0].keys()), set(TELEMETRY_FIELDS))
        self.assertEqual(batch[0]["voltage_v"], 221.4)
        self.assertEqual(buf.read_batch(), [])


if __name__ == "__main__":
    unittest.main()
