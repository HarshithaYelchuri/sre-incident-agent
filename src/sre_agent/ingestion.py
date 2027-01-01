import hashlib
from datetime import UTC, datetime

from .repository import AlertReceipt, NormalizedAlert, SQLiteIncidentRepository
from .schemas import Alert, AlertmanagerWebhook


class AlertIngestionService:
    def __init__(self, repository: SQLiteIncidentRepository) -> None:
        self.repository = repository

    def ingest(self, payload: AlertmanagerWebhook) -> list[AlertReceipt]:
        received_at = datetime.now(UTC)
        normalized = [
            self._normalize(alert, payload.group_key)
            for alert in payload.alerts
        ]
        return self.repository.ingest_alerts(normalized, received_at)

    @staticmethod
    def _normalize(alert: Alert, group_key: str | None) -> NormalizedAlert:
        labels = alert.labels
        service = labels.get("service") or labels.get("app") or "unknown"
        environment = labels.get("environment") or labels.get("env") or "unknown"
        alertname = labels.get("alertname") or "unnamed"
        severity = labels.get("severity", "unknown").lower()

        if group_key:
            group_material = f"alertmanager:{group_key}"
        else:
            group_material = f"{service}:{environment}:{alertname}"
        grouping_key = hashlib.sha256(group_material.encode("utf-8")).hexdigest()
        summary = (
            alert.annotations.get("summary")
            or alert.annotations.get("description")
            or alertname
        )

        return NormalizedAlert(
            alert=alert,
            grouping_key=grouping_key,
            service=service,
            environment=environment,
            alertname=alertname,
            severity=severity,
            summary=summary,
            namespace=labels.get("namespace"),
            pod=labels.get("pod"),
        )

