"""Tests for feeder correlation, energy analytics, SQLite store, and baseline API."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from analytics import EnergyImpactTracker, build_corridor_scorecard
from grid_anomaly_detector import HybridAnomalyDetector
from incident_manager import IncidentManager
from storage import SQLiteGridStore
from telemetry_simulator import SmartPoleSimulator, get_pole_metadata


class TestFeederCorrelationAndBaseline(unittest.TestCase):
    def test_corridor_wide_outage_correlates_to_single_feeder_incident(self) -> None:
        sim = SmartPoleSimulator(csv_path=None, seed=21)
        det = HybridAnomalyDetector(alerts_csv=None)
        mgr = IncidentManager(incidents_csv=None, resolve_after_healthy=2)
        meta = get_pole_metadata(sim.poles)
        corr_map = {pid: p.corridor for pid, p in meta.items()}

        t = datetime(2026, 12, 29, 17, 0, 0)
        sim.set_scenario("normal")
        for i in range(8):
            rows = sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False)
            det.process_batch(rows, persist=False)

        # Trigger feeder_outage on Bole-Estifanos (all 3 poles drop to 0V together)
        sim.set_scenario("feeder_outage", corridor="Bole-Estifanos")
        rows = sim.step(timestamp=t + timedelta(seconds=24), persist=False)
        alerts = det.process_batch(rows, persist=False)
        self.assertEqual(len(alerts), 3)

        mgr.process_cycle(rows, alerts, persist=False)
        incidents = mgr.list_incidents(corridor="Bole-Estifanos")
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "Feeder / Substation Outage")
        self.assertEqual(incidents[0]["pole_id"], "BOLE-ESTIFANOS-FEEDER")
        self.assertEqual(incidents[0]["severity"], "CRITICAL")

        # Severity propagates onto every pole in Bole-Estifanos for the map
        sevs = mgr.active_pole_severities(pole_corridors=corr_map)
        for pid in ("AA-BOL-01", "AA-BOL-02", "AA-BOL-03"):
            self.assertEqual(sevs.get(pid), "CRITICAL")

        # Two healthy cycles auto-resolve the feeder incident
        sim.set_scenario("normal")
        for step in (27, 30):
            r = sim.step(timestamp=t + timedelta(seconds=step), persist=False)
            a = det.process_batch(r, persist=False)
            mgr.process_cycle(r, a, persist=False)
        self.assertEqual(mgr.list_incidents(corridor="Bole-Estifanos")[0]["status"], "RESOLVED")

    def test_single_pole_cut_stays_pole_level_incident(self) -> None:
        sim = SmartPoleSimulator(csv_path=None, seed=22)
        det = HybridAnomalyDetector(alerts_csv=None)
        mgr = IncidentManager(incidents_csv=None, resolve_after_healthy=2)

        t = datetime(2026, 12, 29, 17, 10, 0)
        sim.set_scenario("normal")
        for i in range(8):
            det.process_batch(sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False), persist=False)

        sim.set_scenario("cable_cut", corridor="Piassa")
        rows = sim.step(timestamp=t + timedelta(seconds=24), persist=False)
        alerts = det.process_batch(rows, persist=False)
        mgr.process_cycle(rows, alerts, persist=False)

        incidents = mgr.list_incidents(corridor="Piassa")
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "Sudden Outage / Cable Cut")
        self.assertEqual(incidents[0]["pole_id"], "AA-PIA-02")

    def test_detector_baseline_inspection_api(self) -> None:
        sim = SmartPoleSimulator(csv_path=None, seed=23)
        det = HybridAnomalyDetector(alerts_csv=None)
        t = datetime(2026, 12, 29, 17, 20, 0)
        for i in range(10):
            det.process_batch(sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False), persist=False)
        baseline = det.get_pole_baseline("AA-PIA-01")
        self.assertIsNotNone(baseline)
        self.assertEqual(baseline["samples"], 10)
        self.assertAlmostEqual(baseline["voltage_mean"], 220.0, delta=5.0)
        self.assertIsNone(det.get_pole_baseline("UNKNOWN-POLE"))


class TestAnalyticsAndSQLiteStore(unittest.TestCase):
    def test_energy_impact_and_corridor_scorecard(self) -> None:
        sim = SmartPoleSimulator(csv_path=None, seed=31)
        meta = get_pole_metadata(sim.poles)
        tracker = EnergyImpactTracker(meta, tick_seconds=3.0, tariff_etb_per_kwh=2.5)

        sim.set_scenario("overload", corridor="4-Kilo")
        overload_rows = sim.step(persist=False)
        tracker.update(overload_rows)
        sim.set_scenario("feeder_outage", corridor="Bole-Estifanos")
        outage_rows = sim.step(persist=False)
        tracker.update(outage_rows)

        summary = tracker.summary()
        self.assertGreater(summary["theft_excess_kwh"], 0.0)
        self.assertGreater(summary["unserved_kwh"], 0.0)
        self.assertGreater(summary["total_loss_etb"], 0.0)

        latest_df = pd.DataFrame(outage_rows)
        open_inc = [
            {
                "corridor": "Bole-Estifanos",
                "severity": "CRITICAL",
                "anomaly_type": "Feeder / Substation Outage",
            }
        ]
        card = build_corridor_scorecard(latest_df, {}, meta, open_inc)
        self.assertEqual(len(card), 4)
        self.assertEqual(card[0]["corridor"], "Bole-Estifanos")
        self.assertEqual(card[0]["status"], "FEEDER OUTAGE")

    def test_sqlite_grid_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = SQLiteGridStore(Path(tmpdir) / "test.db")
            sim = SmartPoleSimulator(csv_path=None, seed=40)
            rows = sim.step(persist=False)
            db.write_telemetry(rows)
            db.write_alerts(
                [
                    {
                        "timestamp": rows[0]["timestamp"],
                        "pole_id": "AA-PIA-01",
                        "corridor": "Piassa",
                        "anomaly_type": "Voltage Sag/Surge",
                        "severity": "HIGH",
                        "metric_value": 251.2,
                        "z_score": 5.4,
                        "message": "Surge",
                    }
                ]
            )
            db.upsert_incidents(
                [
                    {
                        "incident_id": "INC-0001",
                        "pole_id": "AA-PIA-01",
                        "corridor": "Piassa",
                        "anomaly_type": "Voltage Sag/Surge",
                        "severity": "HIGH",
                        "status": "OPEN",
                        "first_seen": rows[0]["timestamp"],
                        "last_seen": rows[0]["timestamp"],
                        "resolved_at": "",
                        "duration_sec": 0,
                        "alert_count": 1,
                        "latest_metric": 251.2,
                        "latest_z_score": 5.4,
                        "message": "Surge",
                    }
                ]
            )
            self.assertEqual(db.counts(), {"telemetry": 12, "alerts": 1, "incidents": 1, "citizen_reports": 0})
            hist = db.get_pole_history("AA-PIA-01", limit=10)
            self.assertEqual(len(hist), 1)
            db.clear_incidents_and_alerts()
            self.assertEqual(db.counts(), {"telemetry": 12, "alerts": 0, "incidents": 0, "citizen_reports": 0})


if __name__ == "__main__":
    unittest.main()
