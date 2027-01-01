import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from sre_agent.ingestion import AlertIngestionService
from sre_agent.investigator import Investigator
from sre_agent.kubernetes_evidence import EvidenceError
from sre_agent.outbox_worker import dispatch_once, investigate_once
from sre_agent.repository import SQLiteIncidentRepository
from sre_agent.root_cause import RootCauseError
from sre_agent.runbooks import load_runbooks
from sre_agent.schemas import AlertmanagerWebhook
from sre_agent.slack_publisher import SlackDeliveryError, SlackPublisher

RUNBOOKS = load_runbooks(str(Path(__file__).parent.parent / "runbooks"))
EVENT = {
    "incident_id": "incident-123",
    "alertname": "HighErrorRate",
    "service": "payments",
    "namespace": "shop",
    "pod": None,
    "summary": "Payments error rate is high",
    "starts_at": "2026-12-22T09:00:00+00:00",
}


def ingest(repository, fingerprint="one", status="firing", group_key="group"):
    alert = {
        "status": status,
        "labels": {"alertname": "HighErrorRate", "service": "payments", "namespace": "shop"},
        "annotations": {"summary": "Payments error rate is high"},
        "startsAt": "2026-12-22T09:00:00Z",
        "fingerprint": fingerprint,
    }
    AlertIngestionService(repository).ingest(
        AlertmanagerWebhook.model_validate(
            {"version": "4", "status": status, "groupKey": group_key, "alerts": [alert]}
        )
    )


class FakeSlack:
    def __init__(self):
        self.replies = []
        self.error = None

    async def publish(self, event):
        return "111.222"

    async def post(self, text, thread_ts=None):
        if self.error:
            raise self.error
        self.replies.append((text, thread_ts))


class FakeInvestigator:
    def __init__(self, error=None):
        self.events = []
        self.error = error

    async def investigate(self, event):
        self.events.append(event)
        if self.error:
            raise self.error
        return f"report for {event['fingerprint']}"


@pytest.fixture
def repository(tmp_path):
    return SQLiteIncidentRepository(str(tmp_path / "events.db"))


def test_investigation_waits_for_the_alert_then_replies_in_its_thread(repository):
    ingest(repository)
    slack, investigator = FakeSlack(), FakeInvestigator()

    async def run():
        before_alert = await investigate_once(repository, slack, investigator)
        await dispatch_once(repository, slack)
        after_alert = await investigate_once(repository, slack, investigator)
        again = await investigate_once(repository, slack, investigator)
        return before_alert, after_alert, again

    assert asyncio.run(run()) == (False, True, False)
    assert slack.replies == [("report for one", "111.222")]
    assert investigator.events[0]["namespace"] == "shop"


def test_each_incident_is_investigated_once(repository):
    ingest(repository, "one")
    ingest(repository, "two")
    ingest(repository, "one", status="resolved")
    ingest(repository, "three", group_key="other-group")
    ingest(repository, "never-fired", status="resolved", group_key="resolved-group")
    slack, investigator = FakeSlack(), FakeInvestigator()

    async def run():
        while await dispatch_once(repository, slack):
            pass
        while await investigate_once(repository, slack, investigator):
            pass

    asyncio.run(run())

    assert [event["fingerprint"] for event in investigator.events] == ["one", "three"]


def test_slack_failure_retries_the_saved_report_without_investigating_again(repository):
    ingest(repository)
    slack, investigator = FakeSlack(), FakeInvestigator()
    slack.error = SlackDeliveryError("unavailable")
    now = datetime.now(UTC)

    async def run():
        await dispatch_once(repository, slack, now)
        failed = await investigate_once(repository, slack, investigator, now)
        slack.error = None
        early = await investigate_once(
            repository, slack, investigator, now + timedelta(seconds=4)
        )
        retried = await investigate_once(
            repository, slack, investigator, now + timedelta(seconds=5)
        )
        return failed, early, retried

    assert asyncio.run(run()) == (False, False, True)
    assert len(investigator.events) == 1
    assert slack.replies == [("report for one", "111.222")]


def test_unexpected_investigation_error_does_not_stop_the_worker(repository):
    ingest(repository)
    slack = FakeSlack()

    async def run():
        await dispatch_once(repository, slack)
        return await investigate_once(repository, slack, FakeInvestigator(RuntimeError("bug")))

    assert asyncio.run(run()) is False
    assert repository.get_due_investigation(datetime.now(UTC)) is None
    assert repository.get_due_investigation(datetime.now(UTC) + timedelta(seconds=6)) is not None


def test_slack_post_escapes_mentions_and_replies_in_thread():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "ts": "9.9"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            publisher = SlackPublisher(client, "xoxb-test", "C0123456789")
            return await publisher.post("<!channel> a & b", thread_ts="1.1")

    assert asyncio.run(run()) == "9.9"
    assert sent[0]["text"] == "&lt;!channel&gt; a &amp; b"
    assert sent[0]["thread_ts"] == "1.1"


class StubEvidence:
    def __init__(self, facts=None, error=None):
        self.facts, self.error = facts, error

    async def collect(self, namespace, service, pod):
        if self.error:
            raise self.error
        return self.facts


class StubDrafter:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    async def draft(self, event, evidence, runbook):
        self.calls += 1
        raise self.error


def test_report_still_has_evidence_and_runbook_when_the_model_fails():
    drafter = StubDrafter(RootCauseError("the local model did not answer"))
    investigator = Investigator(RUNBOOKS, StubEvidence(["0 of 2 pods are ready"]), drafter)

    report = asyncio.run(investigator.investigate(EVENT))

    assert "no draft, because the local model did not answer" in report
    assert "E1. 0 of 2 pods are ready" in report
    assert "Runbook: High error rate (high-error-rate.md)" in report


def test_model_is_not_asked_to_guess_without_evidence():
    drafter = StubDrafter(AssertionError("must not be called"))
    investigator = Investigator(
        RUNBOOKS, StubEvidence(error=EvidenceError("the cluster is offline")), drafter
    )

    report = asyncio.run(investigator.investigate(EVENT))

    assert drafter.calls == 0
    assert "Not available: the cluster is offline" in report
    assert "Runbook: High error rate" in report
