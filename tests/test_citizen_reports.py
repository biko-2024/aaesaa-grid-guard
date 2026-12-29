"""Unit and API tests for 9101 Citizen Outage Reports & incident correlation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from storage import SQLiteGridStore, normalize_pole_id


class TestCitizenReportsStorage(unittest.TestCase):
    def test_normalize_pole_id(self) -> None:
        self.assertEqual(normalize_pole_id("PIA-01"), "AA-PIA-01")
        self.assertEqual(normalize_pole_id("bol-02"), "AA-BOL-02")
        self.assertEqual(normalize_pole_id("4kl-03"), "AA-4KL-03")
        self.assertEqual(normalize_pole_id("AA-MEX-01"), "AA-MEX-01")

    def test_correlates_pole_and_feeder_incidents_and_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = SQLiteGridStore(Path(tmpdir) / "reports.db")
            # 1) No open incident -> PENDING_VERIFICATION
            pending = db.add_report(
                telegram_user_id="1001",
                corridor="Piassa",
                pole_id="PIA-01",
                fault_type="Flickering / Dim",
                notes="Dim LED",
            )
            self.assertEqual(pending["pole_id"], "AA-PIA-01")
            self.assertIsNone(pending["linked_incident_id"])
            self.assertEqual(pending["correlation_status"], "PENDING_VERIFICATION")

            # 2) Open pole-level incident -> CONFIRMED_OPEN_INCIDENT
            db.upsert_incidents(
                [
                    {
                        "incident_id": "INC-0010",
                        "pole_id": "AA-PIA-02",
                        "corridor": "Piassa",
                        "anomaly_type": "Sudden Outage / Cable Cut",
                        "severity": "CRITICAL",
                        "status": "OPEN",
                        "first_seen": "2026-12-29 15:50:00",
                        "last_seen": "2026-12-29 15:50:00",
                        "resolved_at": "",
                        "duration_sec": 0,
                        "alert_count": 1,
                        "latest_metric": 0.0,
                        "latest_z_score": -10.0,
                        "message": "Cut",
                    },
                    {
                        "incident_id": "INC-0011",
                        "pole_id": "BOLE-ESTIFANOS-FEEDER",
                        "corridor": "Bole-Estifanos",
                        "anomaly_type": "Feeder / Substation Outage",
                        "severity": "CRITICAL",
                        "status": "OPEN",
                        "first_seen": "2026-12-29 15:50:00",
                        "last_seen": "2026-12-29 15:50:00",
                        "resolved_at": "",
                        "duration_sec": 0,
                        "alert_count": 1,
                        "latest_metric": 0.0,
                        "latest_z_score": -10.0,
                        "message": "Feeder trip",
                    },
                ]
            )

            pole_match = db.add_report(
                telegram_user_id="1002",
                corridor="Piassa",
                pole_id="PIA-02",
                fault_type="Exposed / Cut Wire",
            )
            self.assertEqual(pole_match["linked_incident_id"], "INC-0010")
            self.assertEqual(pole_match["correlation_status"], "CONFIRMED_OPEN_INCIDENT")

            feeder_match = db.add_report(
                telegram_user_id="1003",
                corridor="Bole-Estifanos",
                pole_id="BOL-03",
                fault_type="Dark Pole",
            )
            self.assertEqual(feeder_match["linked_incident_id"], "INC-0011")
            self.assertEqual(feeder_match["correlation_status"], "CONFIRMED_OPEN_INCIDENT")

            conf_counts = db.count_confirmations_by_incident()
            self.assertEqual(conf_counts["INC-0010"], 1)
            self.assertEqual(conf_counts["INC-0011"], 1)

            # Filtering & status updates
            self.assertEqual(len(db.get_open_reports(corridor="Piassa")), 2)
            updated = db.update_report_status(pending["id"], "RESOLVED", notes="Replaced LED driver")
            self.assertEqual(updated["status"], "RESOLVED")
            self.assertEqual(len(db.get_open_reports(corridor="Piassa")), 1)
            self.assertEqual(len(db.get_reports(status="RESOLVED")), 1)


class TestCitizenReportsAPI(unittest.TestCase):
    def test_api_reports_lifecycle(self) -> None:
        import dashboard

        dashboard.bootstrap_runtime_state(seed_steps=10)
        client = dashboard.app.server.test_client()

        # Invalid payload -> 400
        self.assertEqual(client.post("/api/reports", json={"corridor": "Piassa"}).status_code, 400)

        # Create report before incident -> PENDING_VERIFICATION
        r1 = client.post(
            "/api/reports",
            json={
                "telegram_user_id": "999111",
                "corridor": "Piassa",
                "pole_id": "PIA-01",
                "fault_type": "Dark Pole",
                "latitude": 9.0352,
                "longitude": 38.7510,
            },
        )
        self.assertEqual(r1.status_code, 201)
        body1 = r1.get_json()
        self.assertEqual(body1["pole_id"], "AA-PIA-01")
        self.assertEqual(body1["correlation_status"], "PENDING_VERIFICATION")
        self.assertTrue(body1["ticket"].startswith("#9101-"))

        # Inject a voltage surge on AA-PIA-02, then submit a report for PIA-02
        t_resp = client.post(
            "/api/telemetry",
            json={
                "timestamp": "2026-12-29 15:55:00",
                "pole_id": "AA-PIA-02",
                "corridor": "Piassa",
                "voltage_v": 268.0,
                "current_a": 28.5,
                "power_factor": 0.94,
                "load_kw": 7.18,
            },
        )
        self.assertEqual(t_resp.status_code, 201)

        r2 = client.post(
            "/api/reports",
            json={
                "telegram_user_id": "999222",
                "corridor": "Piassa",
                "pole_id": "PIA-02",
                "fault_type": "EV Charger Issue",
            },
        )
        self.assertEqual(r2.status_code, 201)
        body2 = r2.get_json()
        self.assertEqual(body2["correlation_status"], "CONFIRMED_OPEN_INCIDENT")
        self.assertIsNotNone(body2["linked_incident_id"])

        # List filtered
        listed = client.get("/api/reports?status=OPEN&corridor=Piassa")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.get_json()["count"], 2)

        # PATCH status -> RESOLVED
        patch_ok = client.patch(
            f"/api/reports/{body1['report_id']}",
            json={"status": "RESOLVED", "notes": "Crew repaired"},
        )
        self.assertEqual(patch_ok.status_code, 200)
        self.assertEqual(patch_ok.get_json()["report"]["status"], "RESOLVED")

        # Invalid status & missing report
        self.assertEqual(
            client.patch(f"/api/reports/{body1['report_id']}", json={"status": "UNKNOWN"}).status_code,
            400,
        )
        self.assertEqual(
            client.patch("/api/reports/99999", json={"status": "RESOLVED"}).status_code,
            404,
        )

        # Clean reset so workspace stays neat
        dashboard.bootstrap_runtime_state(seed_steps=18)


if __name__ == "__main__":
    unittest.main()
