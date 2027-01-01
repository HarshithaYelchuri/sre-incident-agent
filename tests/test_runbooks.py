from pathlib import Path

import pytest

from sre_agent.runbooks import find_runbook, load_runbooks

RUNBOOKS = load_runbooks(str(Path(__file__).parent.parent / "runbooks"))


@pytest.mark.parametrize(
    ("alertname", "context", "expected"),
    [
        ("HighErrorRate", "", "high-error-rate.md"),
        ("highlatency", "pod was OOMKilled, memory limit", "high-latency.md"),
        ("WorkerDown", "last exit: OOMKilled (code 137), memory limit 64Mi", "out-of-memory.md"),
        ("WorkerDown", "waiting: ImagePullBackOff, registry tag", "image-pull-failure.md"),
        ("CertificateExpiry", "TLS certificate expires in 3 days", None),
    ],
)
def test_runbook_is_found_by_alert_name_then_by_words(alertname, context, expected):
    runbook = find_runbook(RUNBOOKS, alertname, context)

    assert (runbook.source if runbook else None) == expected
