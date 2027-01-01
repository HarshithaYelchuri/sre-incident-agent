import hmac
import sqlite3
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, status

from .config import Settings
from .ingestion import AlertIngestionService
from .repository import SQLiteIncidentRepository
from .schemas import AcceptedAlert, AlertmanagerWebhook, IngestResponse


def create_app(
    settings: Settings,
    repository: SQLiteIncidentRepository | None = None,
) -> FastAPI:
    incident_repository = repository or SQLiteIncidentRepository(settings.database_path)
    ingestion_service = AlertIngestionService(incident_repository)
    app = FastAPI(
        title="SRE Incident Agent",
        version="0.1.0",
        description="Authenticated Alertmanager intake and durable incident tracking.",
    )
    app.state.incident_repository = incident_repository

    def authenticate_alertmanager(
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        expected = settings.alertmanager_webhook_token
        if expected is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Alertmanager webhook authentication is not configured",
            )
        scheme, separator, supplied = (authorization or "").partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/health/live")
    def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def readiness() -> dict[str, str]:
        try:
            incident_repository.healthcheck()
        except sqlite3.Error as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Incident storage is unavailable",
            ) from error
        return {"status": "ready"}

    @app.post(
        "/webhooks/alertmanager",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=IngestResponse,
    )
    def receive_alertmanager_webhook(
        payload: AlertmanagerWebhook,
        _authenticated: Annotated[None, Depends(authenticate_alertmanager)],
    ) -> IngestResponse:
        receipts = ingestion_service.ingest(payload)
        return IngestResponse(
            alerts=[
                AcceptedAlert(
                    fingerprint=receipt.fingerprint,
                    incident_id=receipt.incident_id,
                    status=receipt.status,
                    duplicate=receipt.duplicate,
                )
                for receipt in receipts
            ]
        )

    return app

