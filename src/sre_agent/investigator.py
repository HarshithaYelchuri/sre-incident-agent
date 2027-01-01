import logging
from typing import Any

from .kubernetes_evidence import EvidenceError, KubernetesEvidence
from .root_cause import RootCauseDraft, RootCauseDrafter, RootCauseError
from .runbooks import Runbook, find_runbook

logger = logging.getLogger(__name__)


class Investigator:
    """Builds one report per incident. A missing source is reported, never hidden."""

    def __init__(
        self,
        runbooks: list[Runbook],
        kubernetes: KubernetesEvidence | None = None,
        drafter: RootCauseDrafter | None = None,
    ) -> None:
        self.runbooks = runbooks
        self.kubernetes = kubernetes
        self.drafter = drafter

    async def investigate(self, event: dict[str, Any]) -> str:
        evidence, evidence_problem = await self._collect_evidence(event)
        runbook = find_runbook(
            self.runbooks, event["alertname"], " ".join([event["summary"], *evidence])
        )
        draft, draft_problem = await self._draft(event, evidence, runbook)
        return format_report(event, evidence, evidence_problem, runbook, draft, draft_problem)

    async def _collect_evidence(self, event: dict[str, Any]) -> tuple[list[str], str]:
        if self.kubernetes is None:
            return [], "Kubernetes access is not configured"
        try:
            return (
                await self.kubernetes.collect(
                    event.get("namespace"), event["service"], event.get("pod")
                ),
                "",
            )
        except EvidenceError as error:
            logger.warning("No evidence for incident %s: %s", event["incident_id"], error)
            return [], str(error)

    async def _draft(
        self, event: dict[str, Any], evidence: list[str], runbook: Runbook | None
    ) -> tuple[RootCauseDraft | None, str]:
        if not evidence:
            return None, "there is no evidence to base it on"
        if self.drafter is None:
            return None, "no local model is configured"
        try:
            draft = await self.drafter.draft(event, evidence, runbook)
        except RootCauseError as error:
            logger.warning("No draft for incident %s: %s", event["incident_id"], error)
            return None, str(error)
        return draft, "" if draft else "the evidence does not show a clear failure"


def format_report(
    event: dict[str, Any],
    evidence: list[str],
    evidence_problem: str,
    runbook: Runbook | None,
    draft: RootCauseDraft | None,
    draft_problem: str,
) -> str:
    lines = [f"INVESTIGATION: {' '.join(event['alertname'].split())[:256]}", ""]
    if draft:
        lines += [
            "Likely cause (AI draft, needs human review):",
            f"{draft.likely_cause[:600]} [{', '.join(draft.evidence_ids)}]",
            f"Check next: {draft.next_check[:400]}",
        ]
    else:
        lines.append(f"Likely cause: no draft, because {draft_problem}.")

    lines += ["", "Evidence from Kubernetes:"]
    lines += [f"E{number}. {fact}" for number, fact in enumerate(evidence, start=1)] or [
        f"Not available: {evidence_problem}."
    ]

    if runbook:
        lines += ["", f"Runbook: {runbook.title} ({runbook.source})"]
        lines += [f"{number}. {step}" for number, step in enumerate(runbook.steps, start=1)]
    else:
        lines += ["", "Runbook: none matches this alert."]
    lines += ["", f"Incident ID: {event['incident_id']}"]
    return "\n".join(lines)
