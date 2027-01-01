from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .schemas import Alert


@dataclass(frozen=True)
class NormalizedAlert:
    alert: Alert
    grouping_key: str
    service: str
    environment: str
    alertname: str
    severity: str
    summary: str
    namespace: str | None = None
    pod: str | None = None


@dataclass(frozen=True)
class AlertReceipt:
    fingerprint: str
    incident_id: str
    status: str
    duplicate: bool


@dataclass(frozen=True)
class PendingOutboxEvent:
    id: str
    payload: dict[str, Any]
    attempt_count: int
    next_attempt_at: datetime | None


@dataclass(frozen=True)
class PendingInvestigation:
    incident_id: str
    event: dict[str, Any]
    report: str | None
    attempt_count: int
    thread_ts: str | None


class SQLiteIncidentRepository:
    """Local-development persistence for incidents, timeline events, and the outbox."""

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        if database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    grouping_key TEXT NOT NULL,
                    service TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    alertname TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('open', 'resolved')),
                    opened_at TEXT NOT NULL,
                    resolved_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS incidents_group_state
                    ON incidents (grouping_key, state, opened_at);

                CREATE TABLE IF NOT EXISTS alerts (
                    fingerprint TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL REFERENCES incidents(id),
                    status TEXT NOT NULL CHECK (status IN ('firing', 'resolved')),
                    starts_at TEXT NOT NULL,
                    ends_at TEXT,
                    summary TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS timeline_events (
                    id TEXT PRIMARY KEY,
                    event_key TEXT NOT NULL UNIQUE,
                    incident_id TEXT NOT NULL REFERENCES incidents(id),
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('firing', 'resolved')),
                    received_at TEXT NOT NULL,
                    summary TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE REFERENCES timeline_events(id),
                    incident_id TEXT NOT NULL REFERENCES incidents(id),
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    published_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    slack_ts TEXT
                );
                CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (created_at)
                    WHERE published_at IS NULL;

                CREATE TABLE IF NOT EXISTS investigations (
                    incident_id TEXT PRIMARY KEY REFERENCES incidents(id),
                    outbox_id TEXT NOT NULL REFERENCES outbox(id),
                    report TEXT,
                    published_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT
                );
                """
            )
            outbox_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(outbox)")
            }
            if "attempt_count" not in outbox_columns:
                connection.execute(
                    "ALTER TABLE outbox ADD COLUMN attempt_count "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "next_attempt_at" not in outbox_columns:
                connection.execute("ALTER TABLE outbox ADD COLUMN next_attempt_at TEXT")
            if "slack_ts" not in outbox_columns:
                connection.execute("ALTER TABLE outbox ADD COLUMN slack_ts TEXT")

    def healthcheck(self) -> None:
        with self._connection() as connection:
            connection.execute("SELECT 1").fetchone()

    def get_oldest_pending_outbox(
        self, due_at: datetime | None = None
    ) -> PendingOutboxEvent | None:
        """Return the oldest pending event, or with due_at the oldest one ready to send.

        A ready event has no retry delay left and no earlier pending event for the
        same alert, so a resolved message never overtakes its firing message.
        """
        due = self._timestamp(due_at) if due_at else None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT pending.id, pending.payload, pending.attempt_count,
                       pending.next_attempt_at
                FROM outbox AS pending
                WHERE pending.published_at IS NULL
                  AND (
                    :due IS NULL
                    OR (
                        (pending.next_attempt_at IS NULL OR pending.next_attempt_at <= :due)
                        AND NOT EXISTS (
                            SELECT 1
                            FROM outbox AS earlier
                            JOIN timeline_events AS earlier_event
                                ON earlier_event.id = earlier.event_id
                            JOIN timeline_events AS pending_event
                                ON pending_event.id = pending.event_id
                            WHERE earlier.published_at IS NULL
                              AND earlier.rowid < pending.rowid
                              AND earlier_event.fingerprint = pending_event.fingerprint
                        )
                    )
                  )
                ORDER BY pending.rowid
                LIMIT 1
                """,
                {"due": due},
            ).fetchone()
        if row is None:
            return None

        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            raise TypeError("Outbox event payload must be a JSON object")
        next_attempt_at = (
            datetime.fromisoformat(row["next_attempt_at"])
            if row["next_attempt_at"]
            else None
        )
        return PendingOutboxEvent(
            id=row["id"],
            payload=payload,
            attempt_count=row["attempt_count"],
            next_attempt_at=next_attempt_at,
        )

    def mark_outbox_published(
        self, outbox_id: str, published_at: datetime, slack_ts: str | None = None
    ) -> None:
        with self._connection() as connection:
            result = connection.execute(
                """
                UPDATE outbox
                SET published_at = ?, next_attempt_at = NULL, slack_ts = ?
                WHERE id = ? AND published_at IS NULL
                """,
                (self._timestamp(published_at), slack_ts, outbox_id),
            )
            if result.rowcount != 1:
                raise RuntimeError(f"Pending outbox event {outbox_id} was not found")

    def schedule_outbox_retry(
        self, outbox_id: str, next_attempt_at: datetime
    ) -> int:
        with self._connection() as connection:
            result = connection.execute(
                """
                UPDATE outbox
                SET attempt_count = attempt_count + 1, next_attempt_at = ?
                WHERE id = ? AND published_at IS NULL
                """,
                (
                    next_attempt_at.astimezone(UTC).isoformat(),
                    outbox_id,
                ),
            )
            if result.rowcount != 1:
                raise RuntimeError(f"Pending outbox event {outbox_id} was not found")
            return connection.execute(
                "SELECT attempt_count FROM outbox WHERE id = ?", (outbox_id,)
            ).fetchone()["attempt_count"]

    def pause_pending_outbox(self, until: datetime) -> None:
        paused_until = self._timestamp(until)
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE outbox
                SET next_attempt_at = :until
                WHERE published_at IS NULL
                  AND (next_attempt_at IS NULL OR next_attempt_at < :until)
                """,
                {"until": paused_until},
            )

    def get_due_investigation(self, due_at: datetime) -> PendingInvestigation | None:
        """Return the oldest unfinished investigation whose alert is already in Slack."""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT investigations.incident_id, investigations.report,
                       investigations.attempt_count, outbox.payload, outbox.slack_ts
                FROM investigations
                JOIN outbox ON outbox.id = investigations.outbox_id
                WHERE investigations.published_at IS NULL
                  AND outbox.published_at IS NOT NULL
                  AND (
                    investigations.next_attempt_at IS NULL
                    OR investigations.next_attempt_at <= ?
                  )
                ORDER BY investigations.rowid
                LIMIT 1
                """,
                (self._timestamp(due_at),),
            ).fetchone()
        if row is None:
            return None
        return PendingInvestigation(
            incident_id=row["incident_id"],
            event=json.loads(row["payload"]),
            report=row["report"],
            attempt_count=row["attempt_count"],
            thread_ts=row["slack_ts"],
        )

    def save_investigation_report(self, incident_id: str, report: str) -> None:
        self._update_investigation("report = ?", report, incident_id)

    def mark_investigation_published(self, incident_id: str, published_at: datetime) -> None:
        self._update_investigation("published_at = ?", self._timestamp(published_at), incident_id)

    def schedule_investigation_retry(self, incident_id: str, next_attempt_at: datetime) -> None:
        self._update_investigation(
            "attempt_count = attempt_count + 1, next_attempt_at = ?",
            self._timestamp(next_attempt_at),
            incident_id,
        )

    def _update_investigation(self, assignment: str, value: str, incident_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                f"UPDATE investigations SET {assignment} WHERE incident_id = ?",
                (value, incident_id),
            )

    def ingest_alerts(
        self, alerts: list[NormalizedAlert], received_at: datetime
    ) -> list[AlertReceipt]:
        received = received_at.astimezone(UTC).isoformat()
        receipts: list[AlertReceipt] = []
        with self._connection() as connection:
            # Take the write lock before reading so concurrent webhooks cannot both
            # miss the active incident and each create one.
            connection.execute("BEGIN IMMEDIATE")
            for item in alerts:
                alert = item.alert
                event_key = self._event_key(alert)
                recorded_event = connection.execute(
                    "SELECT incident_id FROM timeline_events WHERE event_key = ?",
                    (event_key,),
                ).fetchone()
                if recorded_event is not None:
                    receipts.append(
                        AlertReceipt(
                            fingerprint=alert.fingerprint,
                            incident_id=recorded_event["incident_id"],
                            status=alert.status,
                            duplicate=True,
                        )
                    )
                    continue

                incident_id = self._find_or_create_incident(connection, item, received)
                connection.execute(
                    """
                    INSERT INTO alerts (
                        fingerprint, incident_id, status, starts_at, ends_at, summary, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(fingerprint) DO UPDATE SET
                        incident_id = excluded.incident_id,
                        status = excluded.status,
                        starts_at = excluded.starts_at,
                        ends_at = excluded.ends_at,
                        summary = excluded.summary,
                        updated_at = excluded.updated_at
                    """,
                    (
                        alert.fingerprint,
                        incident_id,
                        alert.status,
                        self._timestamp(alert.starts_at),
                        self._timestamp(alert.ends_at) if alert.ends_at else None,
                        item.summary,
                        received,
                    ),
                )

                incident = connection.execute(
                    "SELECT severity FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                if self._severity_rank(item.severity) > self._severity_rank(incident["severity"]):
                    connection.execute(
                        "UPDATE incidents SET severity = ? WHERE id = ?",
                        (item.severity, incident_id),
                    )

                incident_state = connection.execute(
                    """
                    SELECT COUNT(*) AS firing_count FROM alerts
                    WHERE incident_id = ? AND status = 'firing'
                    """,
                    (incident_id,),
                ).fetchone()["firing_count"]
                state = "open" if incident_state else "resolved"
                resolved_at = None if incident_state else received
                connection.execute(
                    """
                    UPDATE incidents
                    SET state = ?, resolved_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (state, resolved_at, received, incident_id),
                )

                event_id = str(uuid.uuid4())
                connection.execute(
                    """
                    INSERT INTO timeline_events (
                        id, event_key, incident_id, fingerprint, status, received_at, summary
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        event_key,
                        incident_id,
                        alert.fingerprint,
                        alert.status,
                        received,
                        item.summary,
                    ),
                )
                payload: dict[str, Any] = {
                    "event_id": event_id,
                    "incident_id": incident_id,
                    "fingerprint": alert.fingerprint,
                    "status": alert.status,
                    "service": item.service,
                    "environment": item.environment,
                    "alertname": item.alertname,
                    "severity": item.severity,
                    "starts_at": self._timestamp(alert.starts_at),
                    "ends_at": self._timestamp(alert.ends_at) if alert.ends_at else None,
                    "summary": item.summary,
                    "namespace": item.namespace,
                    "pod": item.pod,
                    "received_at": received,
                }
                outbox_id = str(uuid.uuid4())
                connection.execute(
                    """
                    INSERT INTO outbox (id, event_id, incident_id, payload, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        outbox_id,
                        event_id,
                        incident_id,
                        json.dumps(payload, separators=(",", ":"), sort_keys=True),
                        received,
                    ),
                )
                if alert.status == "firing":
                    # The primary key keeps this to one investigation per incident.
                    connection.execute(
                        "INSERT OR IGNORE INTO investigations (incident_id, outbox_id) "
                        "VALUES (?, ?)",
                        (incident_id, outbox_id),
                    )

                receipts.append(
                    AlertReceipt(
                        fingerprint=alert.fingerprint,
                        incident_id=incident_id,
                        status=alert.status,
                        duplicate=False,
                    )
                )
        return receipts

    @staticmethod
    def _severity_rank(severity: str) -> int:
        return {
            "critical": 4,
            "page": 4,
            "high": 3,
            "warning": 2,
            "medium": 2,
            "low": 1,
            "info": 0,
            "informational": 0,
            "unknown": -1,
        }.get(severity, -1)

    @staticmethod
    def _event_key(alert: Alert) -> str:
        value = "|".join(
            (
                alert.fingerprint,
                alert.status,
                SQLiteIncidentRepository._timestamp(alert.starts_at),
                (
                    SQLiteIncidentRepository._timestamp(alert.ends_at)
                    if alert.ends_at
                    else ""
                ),
            )
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _timestamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat()

    @staticmethod
    def _find_or_create_incident(
        connection: sqlite3.Connection, item: NormalizedAlert, received: str
    ) -> str:
        active = connection.execute(
            """
            SELECT id FROM incidents
            WHERE grouping_key = ? AND state = 'open'
            ORDER BY opened_at DESC LIMIT 1
            """,
            (item.grouping_key,),
        ).fetchone()
        if active is not None:
            return active["id"]

        if item.alert.status == "resolved":
            prior_alert = connection.execute(
                "SELECT incident_id FROM alerts WHERE fingerprint = ?",
                (item.alert.fingerprint,),
            ).fetchone()
            if prior_alert is not None:
                return prior_alert["incident_id"]

        incident_id = str(uuid.uuid4())
        opened_at = (
            SQLiteIncidentRepository._timestamp(item.alert.starts_at)
            if item.alert.status == "firing"
            else received
        )
        resolved_at = None if item.alert.status == "firing" else received
        state = "open" if item.alert.status == "firing" else "resolved"
        connection.execute(
            """
            INSERT INTO incidents (
                id, grouping_key, service, environment, alertname, severity,
                state, opened_at, resolved_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                incident_id,
                item.grouping_key,
                item.service,
                item.environment,
                item.alertname,
                item.severity,
                state,
                opened_at,
                resolved_at,
                received,
            ),
        )
        return incident_id

