import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from sre_agent.config import Settings
from sre_agent.ingestion import AlertIngestionService
from sre_agent.outbox_worker import dispatch_once
from sre_agent.repository import SQLiteIncidentRepository
from sre_agent.schemas import AlertmanagerWebhook
from sre_agent.slack_publisher import (
    SlackDeliveryError,
    SlackPublisher,
    SlackRateLimitedError,
    format_alert_message,
)


def create_pending_event(repository, fingerprint="payments-high-error-rate"):
    payload = AlertmanagerWebhook.model_validate(
        {
            "version": "4",
            "status": "firing",
            "groupKey": "test-group",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "HighErrorRate",
                        "service": "payments",
                        "environment": "test",
                        "severity": "page",
                    },
                    "annotations": {"summary": "Error rate is elevated"},
                    "startsAt": "2026-12-22T09:00:00Z",
                    "fingerprint": fingerprint,
                }
            ],
        }
    )
    AlertIngestionService(repository).ingest(payload)
    return repository.get_oldest_pending_outbox()


class RecordingPublisher:
    def __init__(self, error=None):
        self.error = error
        self.events = []

    async def publish(self, event):
        self.events.append(event)
        if self.error is not None:
            raise self.error


def test_dispatch_publishes_and_marks_outbox_event(tmp_path):
    repository = SQLiteIncidentRepository(str(tmp_path / "events.db"))
    event = create_pending_event(repository)
    now = datetime.now(UTC)
    publisher = RecordingPublisher()

    delivered = asyncio.run(dispatch_once(repository, publisher, now))

    assert delivered is True
    assert publisher.events == [event.payload]
    assert repository.get_oldest_pending_outbox() is None


def test_dispatch_honors_slack_retry_after_without_tight_retry(tmp_path):
    repository = SQLiteIncidentRepository(str(tmp_path / "events.db"))
    event = create_pending_event(repository)
    create_pending_event(repository, "payments-high-error-rate-second")
    now = datetime.now(UTC)
    publisher = RecordingPublisher(SlackRateLimitedError(17))

    first_delivery = asyncio.run(dispatch_once(repository, publisher, now))
    pending = repository.get_oldest_pending_outbox()
    retry_too_early = asyncio.run(dispatch_once(repository, publisher, now + timedelta(seconds=16)))

    assert first_delivery is False
    assert pending.attempt_count == 1
    assert pending.next_attempt_at == now + timedelta(seconds=17)
    assert retry_too_early is False
    assert len(publisher.events) == 1
    assert event.id == pending.id


def test_dispatch_uses_backoff_for_non_rate_limit_delivery_errors(tmp_path):
    repository = SQLiteIncidentRepository(str(tmp_path / "events.db"))
    create_pending_event(repository)
    now = datetime.now(UTC)
    publisher = RecordingPublisher(SlackDeliveryError("temporarily unavailable"))

    delivered = asyncio.run(dispatch_once(repository, publisher, now))
    pending = repository.get_oldest_pending_outbox()

    assert delivered is False
    assert pending.attempt_count == 1
    assert pending.next_attempt_at == now + timedelta(seconds=5)


def test_slack_publisher_posts_plain_text_to_configured_channel():
    captured = {}

    def handler(request):
        captured["headers"] = request.headers
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "ts": "123.456"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            publisher = SlackPublisher(client, "xoxb-test", "C0123456789")
            await publisher.publish(
                {
                    "status": "firing",
                    "alertname": "HighErrorRate",
                    "service": "payments",
                    "environment": "test",
                    "severity": "page",
                    "summary": "Error rate is elevated",
                    "incident_id": "incident-123",
                }
            )

    asyncio.run(run())

    assert captured["headers"]["Authorization"] == "Bearer xoxb-test"
    assert captured["payload"]["channel"] == "C0123456789"
    assert captured["payload"]["mrkdwn"] is False
    assert captured["payload"]["text"] == (
        "ALERT FIRING\n"
        "Alert: HighErrorRate\n"
        "Service: payments\n"
        "Environment: test\n"
        "Severity: page\n"
        "Summary: Error rate is elevated\n"
        "Incident ID: incident-123"
    )


def test_slack_publisher_posts_resolved_alerts():
    captured = {}

    def handler(request):
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            publisher = SlackPublisher(client, "xoxb-test", "C0123456789")
            await publisher.publish(
                {
                    "status": "resolved",
                    "alertname": "HighErrorRate",
                    "service": "payments",
                    "environment": "test",
                    "severity": "page",
                    "summary": "Error rate returned to normal",
                    "incident_id": "incident-123",
                }
            )

    asyncio.run(run())

    assert captured["payload"]["text"].startswith("ALERT RESOLVED\n")


def test_slack_publisher_surfaces_slack_api_errors():
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"ok": False, "error": "missing_scope"})
            )
        ) as client:
            publisher = SlackPublisher(client, "xoxb-test", "C0123456789")
            with pytest.raises(SlackDeliveryError, match="missing_scope"):
                await publisher.publish(
                    {
                        "status": "resolved",
                        "alertname": "Test",
                        "service": "test",
                        "environment": "local",
                        "severity": "info",
                        "summary": "Resolved",
                        "incident_id": "incident-123",
                    }
                )

    asyncio.run(run())


def test_slack_publisher_honors_retry_after_header():
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    429, headers={"Retry-After": "23"}, json={"ok": False}
                )
            )
        ) as client:
            publisher = SlackPublisher(client, "xoxb-test", "C0123456789")
            with pytest.raises(SlackRateLimitedError) as error:
                await publisher.publish(
                    {
                        "status": "firing",
                        "alertname": "Test",
                        "service": "test",
                        "environment": "local",
                        "severity": "info",
                        "summary": "Synthetic alert",
                        "incident_id": "incident-123",
                    }
                )
            assert error.value.retry_after_seconds == 23

    asyncio.run(run())


def test_alert_message_flattens_multiline_untrusted_values():
    message = format_alert_message(
        {
            "status": "firing",
            "alertname": "Alert\n@channel",
            "service": "payments",
            "environment": "test",
            "severity": "page",
            "summary": "Elevated\nerrors",
            "incident_id": "incident-123",
        }
    )

    assert "Alert @channel" in message
    assert "Summary: Elevated errors" in message
    assert "\n@channel" not in message


def test_repository_migrates_existing_outbox_schema(tmp_path):
    database = tmp_path / "legacy.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE outbox (
                id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                incident_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                published_at TEXT
            )
            """
        )

    repository = SQLiteIncidentRepository(str(database))

    pending = repository.get_oldest_pending_outbox()
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(outbox)")}
    assert pending is None
    assert {"attempt_count", "next_attempt_at"}.issubset(columns)


def test_settings_load_slack_configuration(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_ALERT_CHANNEL_ID", "C0123456789")

    settings = Settings.from_env()

    assert settings.slack_bot_token == "xoxb-test"
    assert settings.slack_alert_channel_id == "C0123456789"
