"""Zero-dependency SQLite persistence store (stdlib sqlite3) for Grid Guard.

Stores telemetry, alerts, and incident snapshots alongside the CSV logs so
multi-day history stays fast and lock-safe with no external database server.
"""

from __future__ import annotations

import re
from contextlib import closing, contextmanager
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "grid_guard.db"

VALID_REPORT_STATUSES = ("OPEN", "ACKNOWLEDGED", "RESOLVED")
VALID_FAULT_TYPES = (
    "Dark Pole",
    "Flickering / Dim",
    "Exposed / Cut Wire",
    "EV Charger Issue",
)

_SHORT_POLE_RE = re.compile(r"^(PIA|BOL|4KL|MEX)-(\d{2})$", re.IGNORECASE)


def normalize_pole_id(pole_id: str) -> str:
    """Normalize short citizen pole IDs like 'PIA-01' to canonical 'AA-PIA-01'."""
    cleaned = pole_id.strip().upper()
    if _SHORT_POLE_RE.match(cleaned):
        return f"AA-{cleaned}"
    return cleaned


class SQLiteGridStore:
    """Thread-safe SQLite store for telemetry, alerts, and incidents."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Commit/rollback and deterministically close SQLite handle (Windows-safe)."""
        with self._lock:
            with closing(self._connect()) as conn:
                with conn:
                    yield conn

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    pole_id TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    voltage_v REAL NOT NULL,
                    current_a REAL NOT NULL,
                    power_factor REAL NOT NULL,
                    load_kw REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tel_pole_ts ON telemetry (pole_id, timestamp);

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    pole_id TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    anomaly_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    metric_value REAL NOT NULL,
                    z_score REAL NOT NULL,
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_alert_ts ON alerts (timestamp);

                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    pole_id TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    anomaly_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    resolved_at TEXT NOT NULL,
                    duration_sec INTEGER NOT NULL,
                    alert_count INTEGER NOT NULL,
                    latest_metric REAL NOT NULL,
                    latest_z_score REAL NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS citizen_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id TEXT NOT NULL,
                    corridor TEXT NOT NULL,
                    pole_id TEXT NOT NULL,
                    fault_type TEXT NOT NULL,
                    latitude REAL,
                    longitude REAL,
                    photo_file_id TEXT,
                    linked_incident_id TEXT,
                    correlation_status TEXT NOT NULL DEFAULT 'PENDING_VERIFICATION',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reports_status_corr ON citizen_reports (status, corridor);
                CREATE INDEX IF NOT EXISTS idx_reports_pole ON citizen_reports (pole_id);
                """
            )

    def reset(self) -> None:
        with self._session() as conn:
            conn.executescript(
                "DELETE FROM telemetry; DELETE FROM alerts; DELETE FROM incidents; DELETE FROM citizen_reports;"
            )

    def write_telemetry(self, readings: Sequence[Dict[str, object]]) -> None:
        if not readings:
            return
        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO telemetry (timestamp, pole_id, corridor, voltage_v, current_a, power_factor, load_kw)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(r["timestamp"]),
                        str(r["pole_id"]),
                        str(r["corridor"]),
                        float(r["voltage_v"]),
                        float(r["current_a"]),
                        float(r["power_factor"]),
                        float(r["load_kw"]),
                    )
                    for r in readings
                ],
            )

    def write_alerts(self, alerts: Sequence[Dict[str, object]]) -> None:
        if not alerts:
            return
        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO alerts (timestamp, pole_id, corridor, anomaly_type, severity, metric_value, z_score, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(a["timestamp"]),
                        str(a["pole_id"]),
                        str(a["corridor"]),
                        str(a["anomaly_type"]),
                        str(a["severity"]),
                        float(a["metric_value"]),
                        float(a["z_score"]),
                        str(a["message"]),
                    )
                    for a in alerts
                ],
            )

    def upsert_incidents(self, incidents: Sequence[Dict[str, object]]) -> None:
        if not incidents:
            return
        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO incidents (
                    incident_id, pole_id, corridor, anomaly_type, severity, status,
                    first_seen, last_seen, resolved_at, duration_sec, alert_count,
                    latest_metric, latest_z_score, message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    severity=excluded.severity,
                    status=excluded.status,
                    last_seen=excluded.last_seen,
                    resolved_at=excluded.resolved_at,
                    duration_sec=excluded.duration_sec,
                    alert_count=excluded.alert_count,
                    latest_metric=excluded.latest_metric,
                    latest_z_score=excluded.latest_z_score,
                    message=excluded.message
                """,
                [
                    (
                        str(i["incident_id"]),
                        str(i["pole_id"]),
                        str(i["corridor"]),
                        str(i["anomaly_type"]),
                        str(i["severity"]),
                        str(i["status"]),
                        str(i["first_seen"]),
                        str(i["last_seen"]),
                        str(i["resolved_at"]),
                        int(i["duration_sec"]),
                        int(i["alert_count"]),
                        float(i["latest_metric"]),
                        float(i["latest_z_score"]),
                        str(i["message"]),
                    )
                    for i in incidents
                ],
            )

    def get_pole_history(self, pole_id: str, limit: int = 40) -> List[Dict[str, object]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT timestamp, pole_id, corridor, voltage_v, current_a, power_factor, load_kw
                FROM telemetry
                WHERE pole_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (pole_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def counts(self) -> Dict[str, int]:
        with self._session() as conn:
            return {
                "telemetry": int(conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]),
                "alerts": int(conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]),
                "incidents": int(conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]),
                "citizen_reports": int(conn.execute("SELECT COUNT(*) FROM citizen_reports").fetchone()[0]),
            }

    def clear_incidents_and_alerts(self) -> None:
        with self._session() as conn:
            conn.executescript("DELETE FROM alerts; DELETE FROM incidents;")

    def clear_citizen_reports(self) -> None:
        with self._session() as conn:
            conn.execute("DELETE FROM citizen_reports")

    # ------------------------------------------------------------------
    # 9101 Citizen Outage Reports & Incident Correlation
    # ------------------------------------------------------------------

    def find_matching_open_incident(
        self,
        pole_id: str,
        corridor: Optional[str] = None,
    ) -> Optional[Dict[str, object]]:
        """Find an active Grid Guard incident matching a pole or its corridor feeder."""
        canonical_pole = normalize_pole_id(pole_id)
        feeder_id = f"{corridor.strip().upper()}-FEEDER" if corridor else None
        with self._session() as conn:
            if feeder_id:
                row = conn.execute(
                    """
                    SELECT * FROM incidents
                    WHERE status IN ('OPEN', 'ACKNOWLEDGED')
                      AND (pole_id = ? OR pole_id = ?)
                    ORDER BY CASE WHEN pole_id = ? THEN 0 ELSE 1 END, last_seen DESC
                    LIMIT 1
                    """,
                    (canonical_pole, feeder_id, canonical_pole),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM incidents
                    WHERE status IN ('OPEN', 'ACKNOWLEDGED') AND pole_id = ?
                    ORDER BY last_seen DESC
                    LIMIT 1
                    """,
                    (canonical_pole,),
                ).fetchone()
        return dict(row) if row is not None else None

    def add_report(
        self,
        telegram_user_id: str,
        corridor: str,
        pole_id: str,
        fault_type: str,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        photo_file_id: Optional[str] = None,
        notes: str = "",
        linked_incident_id: Optional[str] = None,
    ) -> Dict[str, object]:
        """Insert a 9101 citizen report and auto-correlate with open incidents."""
        canonical_pole = normalize_pole_id(pole_id)
        clean_corridor = corridor.strip()
        clean_fault = fault_type.strip()
        if not clean_corridor or not canonical_pole or not clean_fault:
            raise ValueError("corridor, pole_id, and fault_type are required")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if linked_incident_id is None:
            match = self.find_matching_open_incident(canonical_pole, clean_corridor)
            linked_incident_id = str(match["incident_id"]) if match is not None else None

        corr_status = "CONFIRMED_OPEN_INCIDENT" if linked_incident_id else "PENDING_VERIFICATION"

        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO citizen_reports (
                    telegram_user_id, corridor, pole_id, fault_type,
                    latitude, longitude, photo_file_id, linked_incident_id,
                    correlation_status, status, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
                """,
                (
                    str(telegram_user_id),
                    clean_corridor,
                    canonical_pole,
                    clean_fault,
                    float(latitude) if latitude is not None else None,
                    float(longitude) if longitude is not None else None,
                    photo_file_id,
                    linked_incident_id,
                    corr_status,
                    notes.strip(),
                    now_str,
                    now_str,
                ),
            )
            report_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM citizen_reports WHERE id = ?", (report_id,)).fetchone()
        return dict(row)

    def get_reports(
        self,
        status: Optional[str] = None,
        corridor: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, object]]:
        """List citizen reports sorted newest-first with optional filters."""
        clauses: List[str] = []
        params: List[object] = []
        if status and status.upper() != "ALL":
            clauses.append("status = ?")
            params.append(status.strip().upper())
        if corridor and corridor != "All Corridors":
            clauses.append("corridor = ?")
            params.append(corridor.strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._session() as conn:
            rows = conn.execute(
                f"SELECT * FROM citizen_reports {where_sql} ORDER BY id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_open_reports(self, corridor: Optional[str] = None) -> List[Dict[str, object]]:
        """Return OPEN and ACKNOWLEDGED citizen reports sorted newest-first."""
        if corridor and corridor != "All Corridors":
            sql = """
                SELECT * FROM citizen_reports
                WHERE status IN ('OPEN', 'ACKNOWLEDGED') AND corridor = ?
                ORDER BY id DESC
            """
            params: tuple = (corridor.strip(),)
        else:
            sql = """
                SELECT * FROM citizen_reports
                WHERE status IN ('OPEN', 'ACKNOWLEDGED')
                ORDER BY id DESC
            """
            params = ()
        with self._session() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_report_by_id(self, report_id: int) -> Optional[Dict[str, object]]:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM citizen_reports WHERE id = ?", (int(report_id),)).fetchone()
        return dict(row) if row is not None else None

    def update_report_status(
        self,
        report_id: int,
        status: str,
        notes: Optional[str] = None,
    ) -> Optional[Dict[str, object]]:
        """Update a citizen report status (OPEN / ACKNOWLEDGED / RESOLVED)."""
        clean_status = status.strip().upper()
        if clean_status not in VALID_REPORT_STATUSES:
            valid = ", ".join(VALID_REPORT_STATUSES)
            raise ValueError(f"Invalid report status '{status}'. Valid options: {valid}")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._session() as conn:
            existing = conn.execute("SELECT * FROM citizen_reports WHERE id = ?", (int(report_id),)).fetchone()
            if existing is None:
                return None
            new_notes = notes.strip() if notes is not None else str(existing["notes"])
            conn.execute(
                """
                UPDATE citizen_reports
                SET status = ?, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (clean_status, new_notes, now_str, int(report_id)),
            )
            row = conn.execute("SELECT * FROM citizen_reports WHERE id = ?", (int(report_id),)).fetchone()
        return dict(row)

    def count_confirmations_by_incident(self) -> Dict[str, int]:
        """Return number of citizen reports linked to each incident_id."""
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT linked_incident_id, COUNT(*) AS cnt
                FROM citizen_reports
                WHERE linked_incident_id IS NOT NULL
                GROUP BY linked_incident_id
                """
            ).fetchall()
        return {str(r["linked_incident_id"]): int(r["cnt"]) for r in rows}
