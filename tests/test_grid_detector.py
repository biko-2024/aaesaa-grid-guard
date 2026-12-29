"""Unit and integration tests for HybridAnomalyDetector and SmartPoleSimulator."""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from grid_anomaly_detector import ALERT_FIELDS, HybridAnomalyDetector
from telemetry_simulator import TELEMETRY_FIELDS, SmartPoleSimulator


def _make_reading(
    pole_id: str = "AA-PIA-01",
    corridor: str = "Piassa",
    voltage_v: float = 220.0,
    load_kw: float = 0.175,
    power_factor: float = 0.95,
    current_a: float | None = None,
    ts: str = "2026-12-29 14:30:00",
) -> dict:
    if current_a is None:
        if voltage_v < 1.0 or load_kw <= 0.0 or power_factor <= 0.0:
            current_a = 0.0
        else:
            current_a = round((load_kw * 1000.0) / (voltage_v * power_factor), 3)
    return {
        "timestamp": ts,
        "pole_id": pole_id,
        "corridor": corridor,
        "voltage_v": voltage_v,
        "current_a": current_a,
        "power_factor": power_factor,
        "load_kw": load_kw,
    }


class TestHybridAnomalyDetector(unittest.TestCase):
    def setUp(self) -> None:
        self.detector = HybridAnomalyDetector(alerts_csv=None, window_size=30, min_samples=5)

    def _warmup_pole(
        self,
        pole_id: str = "AA-PIA-01",
        corridor: str = "Piassa",
        base_load_kw: float = 0.175,
        steps: int = 12,
    ) -> None:
        t = datetime(2026, 12, 29, 14, 0, 0)
        for i in range(steps):
            v = 220.0 + ((i % 3) - 1) * 1.5
            load = base_load_kw + ((i % 2) - 0.5) * 0.01
            pf = 0.95 + ((i % 3) - 1) * 0.01
            alert = self.detector.evaluate_reading(
                _make_reading(
                    pole_id=pole_id,
                    corridor=corridor,
                    voltage_v=v,
                    load_kw=load,
                    power_factor=pf,
                    ts=(t + timedelta(seconds=i * 3)).strftime("%Y-%m-%d %H:%M:%S"),
                ),
                persist=False,
            )
            self.assertIsNone(alert, f"Unexpected false positive during warmup: {alert}")

    def test_normal_readings_do_not_false_trigger(self) -> None:
        sim = SmartPoleSimulator(csv_path=None, seed=7)
        sim.set_scenario("normal")
        t = datetime(2026, 12, 29, 14, 0, 0)
        false_alerts = []
        for i in range(30):
            batch = sim.step(timestamp=t + timedelta(seconds=i * 3), persist=False)
            false_alerts.extend(self.detector.process_batch(batch, persist=False))
        self.assertEqual(false_alerts, [], f"Expected zero false alerts, got {false_alerts}")

    def test_voltage_sag_triggers_correct_type(self) -> None:
        self._warmup_pole()
        alert = self.detector.evaluate_reading(_make_reading(voltage_v=168.0), persist=False)
        self.assertIsNotNone(alert)
        self.assertEqual(alert["anomaly_type"], "Voltage Sag/Surge")
        self.assertEqual(alert["severity"], "CRITICAL")
        self.assertIn("sag", alert["message"].lower())

    def test_voltage_surge_triggers_correct_type(self) -> None:
        self._warmup_pole()
        alert = self.detector.evaluate_reading(_make_reading(voltage_v=264.0), persist=False)
        self.assertIsNotNone(alert)
        self.assertEqual(alert["anomaly_type"], "Voltage Sag/Surge")
        self.assertEqual(alert["severity"], "CRITICAL")
        self.assertIn("surge", alert["message"].lower())

    def test_cable_cut_outage_triggers_critical_not_low_pf(self) -> None:
        self._warmup_pole()
        alert = self.detector.evaluate_reading(
            _make_reading(voltage_v=0.0, load_kw=0.0, power_factor=0.0, current_a=0.0),
            persist=False,
        )
        self.assertIsNotNone(alert)
        self.assertEqual(alert["anomaly_type"], "Sudden Outage / Cable Cut")
        self.assertEqual(alert["severity"], "CRITICAL")

    def test_overload_spike_on_led_and_ev_poles(self) -> None:
        # LED-only pole with illegal tap
        self._warmup_pole(pole_id="AA-4KL-01", corridor="4-Kilo", base_load_kw=0.175)
        led_alert = self.detector.evaluate_reading(
            _make_reading(
                pole_id="AA-4KL-01",
                corridor="4-Kilo",
                voltage_v=220.0,
                load_kw=4.5,
                power_factor=0.84,
            ),
            persist=False,
        )
        self.assertIsNotNone(led_alert)
        self.assertEqual(led_alert["anomaly_type"], "Overload Spike")

        # EV-equipped pole drawing above 11kW rating
        self._warmup_pole(pole_id="AA-BOL-01", corridor="Bole-Estifanos", base_load_kw=8.9)
        ev_alert = self.detector.evaluate_reading(
            _make_reading(
                pole_id="AA-BOL-01",
                corridor="Bole-Estifanos",
                voltage_v=220.0,
                load_kw=15.2,
                power_factor=0.83,
            ),
            persist=False,
        )
        self.assertIsNotNone(ev_alert)
        self.assertEqual(ev_alert["anomaly_type"], "Overload Spike")
        self.assertEqual(ev_alert["severity"], "CRITICAL")

    def test_low_power_factor_triggers_correct_type(self) -> None:
        self._warmup_pole(pole_id="AA-MEX-02", corridor="Mexico", base_load_kw=0.175)
        alert = self.detector.evaluate_reading(
            _make_reading(
                pole_id="AA-MEX-02",
                corridor="Mexico",
                voltage_v=220.0,
                load_kw=0.18,
                power_factor=0.61,
            ),
            persist=False,
        )
        self.assertIsNotNone(alert)
        self.assertEqual(alert["anomaly_type"], "Low Power Factor")
        self.assertEqual(alert["severity"], "HIGH")

    def test_sustained_fault_does_not_poison_baseline(self) -> None:
        self._warmup_pole(pole_id="AA-PIA-03", corridor="Piassa", base_load_kw=0.175, steps=15)
        # Repeat a sustained voltage surge 20 times; every reading must still flag
        for _ in range(20):
            alert = self.detector.evaluate_reading(
                _make_reading(pole_id="AA-PIA-03", corridor="Piassa", voltage_v=262.0),
                persist=False,
            )
            self.assertIsNotNone(alert)
            self.assertEqual(alert["anomaly_type"], "Voltage Sag/Surge")

    def test_simulator_and_detector_csv_schemas(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tel_path = Path(tmpdir) / "telemetry.csv"
            alert_path = Path(tmpdir) / "alerts.csv"

            sim = SmartPoleSimulator(csv_path=tel_path, seed=123)
            det = HybridAnomalyDetector(alerts_csv=alert_path)

            sim.set_scenario("normal")
            for _ in range(8):
                rows = sim.step(persist=True)
                det.process_batch(rows, persist=True)

            sim.set_scenario("cable_cut")
            cut_rows = sim.step(persist=True)
            alerts = det.process_batch(cut_rows, persist=True)
            self.assertEqual(len(alerts), 4)  # 1 designated pole per corridor

            with tel_path.open("r", encoding="utf-8", newline="") as fh:
                tel_reader = csv.DictReader(fh)
                self.assertEqual(tel_reader.fieldnames, TELEMETRY_FIELDS)
                tel_rows = list(tel_reader)
            self.assertEqual(len(tel_rows), 9 * 12)

            with alert_path.open("r", encoding="utf-8", newline="") as fh:
                alert_reader = csv.DictReader(fh)
                self.assertEqual(alert_reader.fieldnames, ALERT_FIELDS)
                alert_rows = list(alert_reader)
            self.assertEqual(len(alert_rows), 4)
            for row in alert_rows:
                self.assertEqual(row["anomaly_type"], "Sudden Outage / Cable Cut")

    def test_all_four_simulator_scenarios_map_cleanly(self) -> None:
        scenarios = [
            ("voltage_sag_surge", "Voltage Sag/Surge"),
            ("cable_cut", "Sudden Outage / Cable Cut"),
            ("overload", "Overload Spike"),
        ]
        for sc_name, expected_type in scenarios:
            with self.subTest(scenario=sc_name):
                sim = SmartPoleSimulator(csv_path=None, seed=99)
                det = HybridAnomalyDetector(alerts_csv=None)
                sim.set_scenario("normal")
                for _ in range(10):
                    det.process_batch(sim.step(persist=False), persist=False)

                sim.set_scenario(sc_name)
                alerts = det.process_batch(sim.step(persist=False), persist=False)
                self.assertTrue(len(alerts) >= 4, f"Expected >=4 alerts for {sc_name}, got {len(alerts)}")
                for alert in alerts:
                    self.assertEqual(alert["anomaly_type"], expected_type)


if __name__ == "__main__":
    unittest.main()
