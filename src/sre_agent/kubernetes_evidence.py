import asyncio
import json
import re
from datetime import datetime
from typing import Any

KUBECTL_TIMEOUT_SECONDS = 15
MAX_UNHEALTHY_CONTAINERS = 3
MAX_WARNINGS = 3
MAX_LOG_LINES = 6
MAX_FACT_LENGTH = 300
# The namespace is the only alert label that reaches the command line, so it is checked.
_NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_SECRETS = (
    re.compile(r"(?i)(\bauthorization\b[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+)[^\s\"',;]+"),
    re.compile(
        r"(?i)([\w-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)[\w-]*"
        r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
    ),
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s/]+(?=@)"),
    re.compile(r"()\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"()\bxox[a-z]-[\w-]+"),
    re.compile(r"()\beyJ[\w-]+\.[\w-]+\.[\w-]+"),
)


class EvidenceError(RuntimeError):
    pass


class KubernetesEvidence:
    """Collects facts using only `kubectl get` and `kubectl logs`."""

    def __init__(self, context: str) -> None:
        self.context = context

    async def collect(
        self, namespace: str | None, service: str, pod: str | None = None
    ) -> list[str]:
        if not namespace:
            raise EvidenceError("the alert has no namespace label")
        if not _NAMESPACE.fullmatch(namespace):
            raise EvidenceError("the alert has an invalid namespace label")

        pods, replica_sets, events = await asyncio.gather(
            self._get("pods", namespace),
            self._get("replicasets.apps", namespace),
            self._get("events", namespace, "--field-selector=type=Warning"),
        )
        pods = [item for item in pods if _belongs_to(item, service, pod)]
        if not pods:
            return [f"No pods were found for {service} in namespace {namespace}"]

        unhealthy = [found for item in pods for found in _unhealthy_containers(item)]
        ready = sum(_is_ready(item) for item in pods)
        facts = [f"{ready} of {len(pods)} pods are ready for {service} in {namespace}"]
        facts += [fact for _, _, fact in unhealthy[:MAX_UNHEALTHY_CONTAINERS]]
        facts += _rollout([item for item in replica_sets if _belongs_to(item, service)])
        facts += _warnings(events, {item["metadata"]["name"] for item in pods})
        if unhealthy:
            pod_name, container, _ = unhealthy[0]
        else:
            pod_name = pods[0]["metadata"]["name"]
            container = pods[0]["spec"]["containers"][0]["name"]
        facts += await self._logs(namespace, pod_name, container, previous=bool(unhealthy))
        return [redact(" ".join(fact.split()))[:MAX_FACT_LENGTH] for fact in facts]

    async def _get(self, resource: str, namespace: str, *options: str) -> list[dict[str, Any]]:
        output = await self._kubectl("get", resource, f"--namespace={namespace}", *options, "-ojson")
        try:
            return json.loads(output)["items"]
        except (ValueError, KeyError, TypeError) as error:
            raise EvidenceError("kubectl returned an unexpected response") from error

    async def _logs(
        self, namespace: str, pod: str, container: str, previous: bool
    ) -> list[str]:
        command = ("logs", pod, f"--namespace={namespace}", f"--container={container}", "--tail=50")
        for options in (["--previous"], []) if previous else ([],):
            try:
                output = await self._kubectl(*command, *options)
            except EvidenceError:
                continue
            # kubectl reports success with this text when the crashed container is already gone.
            lines = list(
                dict.fromkeys(
                    line.strip()
                    for line in output.splitlines()
                    if line.strip() and not line.startswith("unable to retrieve container logs")
                )
            )
            if lines:
                return [f"Log from {pod}: {line}" for line in lines[-MAX_LOG_LINES:]]
        return [f"Logs are not available for {pod}"]

    async def _kubectl(self, *arguments: str) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                "kubectl",
                f"--context={self.context}",
                *arguments,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            raise EvidenceError("kubectl could not be started") from error
        try:
            output, errors = await asyncio.wait_for(
                process.communicate(), KUBECTL_TIMEOUT_SECONDS
            )
        except TimeoutError as error:
            raise EvidenceError("the Kubernetes cluster did not answer in time") from error
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            detail = errors.decode("utf-8", "replace").strip().splitlines()
            reason = redact(detail[-1])[:200] if detail else "unknown error"
            raise EvidenceError(f"kubectl failed: {reason}")
        return output.decode("utf-8", "replace")


def redact(text: str) -> str:
    for pattern in _SECRETS:
        text = pattern.sub(r"\1[REDACTED]", text)
    return text


def _belongs_to(item: dict[str, Any], service: str, pod: str | None = None) -> bool:
    metadata = item["metadata"]
    labels = metadata.get("labels") or {}
    return (pod is not None and metadata["name"] == pod) or service in (
        labels.get("app"),
        labels.get("app.kubernetes.io/name"),
    )


def _is_ready(pod: dict[str, Any]) -> bool:
    return any(
        item["type"] == "Ready" and item["status"] == "True"
        for item in pod.get("status", {}).get("conditions", [])
    )


def _unhealthy_containers(pod: dict[str, Any]) -> list[tuple[str, str, str]]:
    found = []
    limits = {
        item["name"]: item.get("resources", {}).get("limits", {}).get("memory")
        for item in pod["spec"]["containers"]
    }
    for container in pod.get("status", {}).get("containerStatuses", []):
        waiting = container.get("state", {}).get("waiting", {})
        ended = (
            container.get("state", {}).get("terminated")
            or container.get("lastState", {}).get("terminated")
            or {}
        )
        if container.get("ready") and not container.get("restartCount"):
            continue
        name = container["name"]
        details = [f"{container.get('restartCount', 0)} restarts"]
        if waiting.get("reason"):
            details.append(f"waiting: {waiting['reason']}")
        if ended:
            details.append(
                f"last exit: {ended.get('reason', 'unknown')} (code {ended.get('exitCode')})"
            )
        if ended.get("reason") == "OOMKilled" and limits.get(name):
            details.append(f"memory limit {limits[name]}")
        found.append(
            (
                pod["metadata"]["name"],
                name,
                f"Pod {pod['metadata']['name']}, container {name}: {', '.join(details)}",
            )
        )
    return found


def _rollout(replica_sets: list[dict[str, Any]]) -> list[str]:
    versions = sorted(replica_sets, key=lambda item: item["metadata"]["creationTimestamp"])
    if not versions:
        return []
    newest = versions[-1]
    created = datetime.fromisoformat(newest["metadata"]["creationTimestamp"])
    fact = f"Newest rollout at {created:%Y-%m-%d %H:%M} UTC uses image {_images(newest)}"
    if len(versions) > 1:
        fact += f"; the previous version used {_images(versions[-2])}"
    return [fact]


def _images(replica_set: dict[str, Any]) -> str:
    return ", ".join(
        container["image"] for container in replica_set["spec"]["template"]["spec"]["containers"]
    )


def _warnings(events: list[dict[str, Any]], pod_names: set[str]) -> list[str]:
    related = [item for item in events if item["involvedObject"].get("name") in pod_names]
    related.sort(
        key=lambda item: item.get("lastTimestamp") or item["metadata"]["creationTimestamp"],
        reverse=True,
    )
    unique = dict.fromkeys(
        f"Kubernetes warning {item.get('reason', 'Unknown')}: {item.get('message', '')}"
        for item in related
    )
    return list(unique)[:MAX_WARNINGS]
