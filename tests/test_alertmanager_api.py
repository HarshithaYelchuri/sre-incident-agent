import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from sre_agent.app import create_app
from sre_agent.config import Settings


def create_client(tmp_path, token: str | None = "test-token"):
    database = tmp_path / "incidents.db"
    app = create_app(
        Settings(
            alertmanager_webhook_token=token,
            database_path=str(database),
        )
    )
    return TestClient(app), database


def alert(status: str, fingerprint: str, instance: str) -> dict:
    return {
        "status": status,
        "labels": {
            "alertname": "HighErrorRate",
            "service": "payments",
            "environment": "test",
            "severity": "page",
            "instance": instance,
        },
        "annotations": {"summary": "Payments error rate is high"},
        "startsAt": "2026-12-18T10:00:00Z",
        "endsAt": "2026-12-18T10:00:00Z" if status == "resolved" else "0001-01-01T00:00:00Z",
        "fingerprint": fingerprint,
    }


def post_alerts(client: TestClient, alerts: list[dict], status: str = "firing"):
    return client.post(
        "/webhooks/alertmanager",
        headers={"Authorization": "Bearer test-token"},
        json={
            "version": "4",
            "groupKey": "{}:{alertname=\"HighErrorRate\"}",
            "status": status,
            "alerts": alerts,
        },
    )


def test_firing_alert_is_persisted_and_acknowledged(tmp_path):
    client, database = create_client(tmp_path)

    response = post_alerts(client, [alert("firing", "abc123", "pod-1")])

    assert response.status_code == 202
    body = response.json()
    assert body["accepted"] is True
    assert body["alerts"][0]["fingerprint"] == "abc123"
    assert body["alerts"][0]["duplicate"] is False
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM timeline_events").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1
        assert connection.execute("SELECT state FROM incidents").fetchone()[0] == "open"


def test_webhook_rejects_missing_or_invalid_credentials(tmp_path):
    client, _ = create_client(tmp_path)
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [alert("firing", "abc123", "pod-1")],
    }

    assert client.post("/webhooks/alertmanager", json=payload).status_code == 401
    assert (
        client.post(
            "/webhooks/alertmanager",
            headers={"Authorization": "Bearer wrong"},
            json=payload,
        ).status_code
        == 401
    )


def test_webhook_fails_closed_when_token_is_not_configured(tmp_path):
    client, _ = create_client(tmp_path, token=None)
    response = client.post(
        "/webhooks/alertmanager",
        headers={"Authorization": "Bearer any-token"},
        json={
            "version": "4",
            "status": "firing",
            "alerts": [alert("firing", "abc123", "pod-1")],
        },
    )

    assert response.status_code == 503


def test_invalid_alert_payload_is_rejected(tmp_path):
    client, _ = create_client(tmp_path)
    response = client.post(
        "/webhooks/alertmanager",
        headers={"Authorization": "Bearer test-token"},
        json={"version": "4", "status": "firing", "alerts": []},
    )

    assert response.status_code == 422


def test_alert_timestamps_must_include_a_timezone(tmp_path):
    client, _ = create_client(tmp_path)
    invalid_alert = alert("firing", "abc123", "pod-1")
    invalid_alert["startsAt"] = "2026-12-18T10:00:00"
    response = post_alerts(client, [invalid_alert])

    assert response.status_code == 422


def test_retried_alert_is_idempotent(tmp_path):
    client, database = create_client(tmp_path)
    payload = [alert("firing", "abc123", "pod-1")]

    first = post_alerts(client, payload)
    retry = post_alerts(client, payload)

    assert first.status_code == retry.status_code == 202
    assert first.json()["alerts"][0]["incident_id"] == retry.json()["alerts"][0]["incident_id"]
    assert retry.json()["alerts"][0]["duplicate"] is True
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM timeline_events").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_incident_resolves_only_after_all_grouped_alerts_resolve(tmp_path):
    client, database = create_client(tmp_path)

    fired = post_alerts(
        client,
        [alert("firing", "abc123", "pod-1"), alert("firing", "def456", "pod-2")],
    )
    incident_ids = {item["incident_id"] for item in fired.json()["alerts"]}
    assert len(incident_ids) == 1

    mixed = post_alerts(
        client,
        [alert("resolved", "abc123", "pod-1"), alert("firing", "def456", "pod-2")],
        status="resolved",
    )
    assert mixed.status_code == 202
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state FROM incidents").fetchone()[0] == "open"

    resolved = post_alerts(
        client,
        [alert("resolved", "def456", "pod-2")],
        status="resolved",
    )
    assert resolved.status_code == 202
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state FROM incidents").fetchone()[0] == "resolved"


def test_health_endpoints_report_liveness_and_readiness(tmp_path):
    client, _ = create_client(tmp_path)

    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").json() == {"status": "ready"}


def test_simultaneous_alerts_in_one_group_share_an_incident(tmp_path):
    client, database = create_client(tmp_path)
    fingerprints = ["pod-1", "pod-2", "pod-3", "pod-4"]
    barrier = Barrier(len(fingerprints))

    def fire(fingerprint: str) -> int:
        barrier.wait(timeout=10)
        return post_alerts(client, [alert("firing", fingerprint, fingerprint)]).status_code

    with ThreadPoolExecutor(len(fingerprints)) as executor:
        statuses = list(executor.map(fire, fingerprints))

    assert statuses == [202] * len(fingerprints)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1


def test_late_repeat_of_a_firing_alert_does_not_reopen_a_resolved_incident(tmp_path):
    client, database = create_client(tmp_path)
    fired = post_alerts(client, [alert("firing", "abc123", "pod-1")])
    post_alerts(client, [alert("resolved", "abc123", "pod-1")], status="resolved")

    late = post_alerts(client, [alert("firing", "abc123", "pod-1")])

    assert late.json()["alerts"][0]["duplicate"] is True
    assert (
        late.json()["alerts"][0]["incident_id"]
        == fired.json()["alerts"][0]["incident_id"]
    )
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT state FROM incidents").fetchall() == [("resolved",)]
        assert connection.execute("SELECT status FROM alerts").fetchall() == [("resolved",)]


def test_alert_that_fires_again_after_resolving_opens_a_new_incident(tmp_path):
    client, database = create_client(tmp_path)
    post_alerts(client, [alert("firing", "abc123", "pod-1")])
    post_alerts(client, [alert("resolved", "abc123", "pod-1")], status="resolved")
    refired = alert("firing", "abc123", "pod-1")
    refired["startsAt"] = "2026-12-18T11:00:00Z"

    response = post_alerts(client, [refired])

    assert response.json()["alerts"][0]["duplicate"] is False
    with sqlite3.connect(database) as connection:
        states = connection.execute("SELECT state FROM incidents ORDER BY state").fetchall()
    assert states == [("open",), ("resolved",)]
