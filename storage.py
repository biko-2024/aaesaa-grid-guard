"""Zero-dependency SQLite persistence store (stdlib sqlite3) for Grid Guard.

Stores telemetry, alerts, and incident snapshots alongside the CSV logs so
multi-day history stays fast and lock-safe with no external database server.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3
import threading
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "grid_guard.db"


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
                """
            )

    def reset(self) -> None:
        with self._session() as conn:
            conn.executescript("DELETE FROM telemetry; DELETE FROM alerts; DELETE FROM incidents;")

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
            }

    def clear_incidents_and_alerts(self) -> None:
        with self._session() as conn:
            conn.executescript("DELETE FROM alerts; DELETE FROM incidents;")
