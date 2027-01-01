import asyncio
import json

import httpx
import pytest

from sre_agent.root_cause import RootCauseDrafter, RootCauseError

EVENT = {
    "alertname": "HighErrorRate",
    "service": "payments",
    "summary": "Payments error rate is high",
    "starts_at": "2026-12-22T09:00:00+00:00",
}


def draft_with(answer, evidence=("pods are down", "database refused connection")):
    def handler(request):
        content = answer if isinstance(answer, str) else json.dumps(answer)
        return httpx.Response(200, json={"message": {"content": content}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            drafter = RootCauseDrafter(client, "http://model", "test-model")
            return await drafter.draft(EVENT, list(evidence), None)

    return asyncio.run(run())


def test_draft_keeps_only_evidence_that_exists():
    draft = draft_with(
        {"evidence_ids": ["E2", "E9"], "likely_cause": "Database down", "next_check": "Check it"}
    )

    assert draft.evidence_ids == ("E2",)
    assert draft.likely_cause == "Database down"


@pytest.mark.parametrize("cited", [[], ["E9"]])
def test_draft_without_real_evidence_is_dropped(cited):
    answer = {"evidence_ids": cited, "likely_cause": "A guess", "next_check": "Check"}

    assert draft_with(answer) is None


def test_healthy_evidence_never_gets_a_cause():
    healthy = ("2 of 2 pods are ready for payments in shop", "Log from payments-1: GET /health 200")
    answer = {"evidence_ids": ["E1"], "likely_cause": "Bad rollout", "next_check": "Check"}

    assert draft_with(answer, healthy) is None
    assert draft_with(answer, (*healthy, "Log from payments-1: database refused")) is None


@pytest.mark.parametrize("answer", ["not json", "[]", {"likely_cause": "no ids"}])
def test_invalid_model_answer_is_reported(answer):
    with pytest.raises(RootCauseError):
        draft_with(answer)
