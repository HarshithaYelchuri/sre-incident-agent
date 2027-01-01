import asyncio
import json

import pytest

from sre_agent.kubernetes_evidence import EvidenceError, KubernetesEvidence, redact


def pod(name, app="payments", ready=True, **container):
    return {
        "metadata": {"name": name, "labels": {"app": app}},
        "spec": {
            "containers": [{"name": "app", "resources": {"limits": {"memory": "64Mi"}}}]
        },
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [
                {"name": "app", "ready": ready, "restartCount": 0, "state": {}, **container}
            ],
        },
    }


def replica_set(image, created):
    return {
        "metadata": {"name": image, "labels": {"app": "payments"}, "creationTimestamp": created},
        "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
    }


def fake_kubectl(monkeypatch, responses):
    commands = []

    async def run(self, *arguments):
        commands.append(arguments)
        key = "logs" if arguments[0] == "logs" else arguments[1]
        answer = responses.get(key, {"items": []})
        return answer if isinstance(answer, str) else json.dumps(answer)

    monkeypatch.setattr(KubernetesEvidence, "_kubectl", run)
    return commands


def test_evidence_describes_the_failing_service_only(monkeypatch):
    broken = pod(
        "payments-1",
        ready=False,
        restartCount=6,
        state={"waiting": {"reason": "CrashLoopBackOff"}},
        lastState={"terminated": {"reason": "OOMKilled", "exitCode": 137}},
    )
    warning = {
        "involvedObject": {"name": "payments-1"},
        "metadata": {"creationTimestamp": "2026-12-22T09:00:00Z"},
        "reason": "BackOff",
        "message": "restarting failed container",
    }
    unrelated = {**warning, "involvedObject": {"name": "orders-1"}, "reason": "Unrelated"}
    commands = fake_kubectl(
        monkeypatch,
        {
            "pods": {"items": [broken, pod("payments-2"), pod("orders-1", app="orders")]},
            "replicasets.apps": {
                "items": [
                    replica_set("payments:2", "2026-12-22T08:55:00Z"),
                    replica_set("payments:1", "2026-12-20T08:00:00Z"),
                ]
            },
            "events": {"items": [warning, unrelated]},
            "logs": "loading cache\npassword=hunter2 rejected\n",
        },
    )

    facts = asyncio.run(KubernetesEvidence("test").collect("shop", "payments"))

    assert facts == [
        "1 of 2 pods are ready for payments in shop",
        ("Pod payments-1, container app: 6 restarts, waiting: CrashLoopBackOff, "
        "last exit: OOMKilled (code 137), memory limit 64Mi"),
        ("Newest rollout at 2026-12-22 08:55 UTC uses image payments:2; "
        "the previous version used payments:1"),
        "Kubernetes warning BackOff: restarting failed container",
        "Log from payments-1: loading cache",
        "Log from payments-1: password=[REDACTED] rejected",
    ]
    assert {command[0] for command in commands} == {"get", "logs"}


def test_current_logs_are_used_when_the_crashed_container_is_gone(monkeypatch):
    async def run(self, *arguments):
        if arguments[0] == "logs":
            if "--previous" in arguments:
                return "unable to retrieve container logs for containerd://be06a101"
            return "FATAL: cannot connect to payments-db:5432\n"
        pods = [pod("payments-1", ready=False, restartCount=2)] if arguments[1] == "pods" else []
        return json.dumps({"items": pods})

    monkeypatch.setattr(KubernetesEvidence, "_kubectl", run)

    facts = asyncio.run(KubernetesEvidence("test").collect("shop", "payments"))

    assert facts[-1] == "Log from payments-1: FATAL: cannot connect to payments-db:5432"


@pytest.mark.parametrize("namespace", [None, "", "--kubeconfig=evil", "shop;rm", "Shop", "a b"])
def test_invalid_namespace_never_reaches_kubectl(monkeypatch, namespace):
    commands = fake_kubectl(monkeypatch, {})

    with pytest.raises(EvidenceError, match="namespace"):
        asyncio.run(KubernetesEvidence("test").collect(namespace, "payments"))

    assert commands == []


@pytest.mark.parametrize(
    "secret_line",
    [
        "DB_PASSWORD=s3cr3t-value",
        '{"api_key": "s3cr3t-value", "user": "a"}',
        "password: 's3cr3t-value'",
        "Authorization: Bearer s3cr3t-value",
        "connecting to postgres://app:s3cr3t-value@db:5432/shop",
        "url=postgres://app:p@s3cr3t-value@db/shop",
        "AWS_SECRET_ACCESS_KEY=s3cr3t-value",
    ],
)
def test_secrets_are_redacted(secret_line):
    assert "s3cr3t-value" not in redact(secret_line)
    assert "[REDACTED]" in redact(secret_line)
