import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
from dotenv import load_dotenv

from .config import Settings
from .investigator import Investigator
from .kubernetes_evidence import KubernetesEvidence
from .repository import PendingOutboxEvent, SQLiteIncidentRepository
from .root_cause import RootCauseDrafter
from .runbooks import load_runbooks
from .slack_publisher import (
    SlackDeliveryError,
    SlackPublisher,
    SlackRateLimitedError,
)

logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 2
MAX_RETRY_DELAY_SECONDS = 300
MODEL_TIMEOUT_SECONDS = 300


async def dispatch_once(
    repository: SQLiteIncidentRepository,
    publisher: SlackPublisher,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(UTC)
    event = repository.get_oldest_pending_outbox(due_at=current_time)
    if event is None:
        return False

    try:
        slack_ts = await publisher.publish(event.payload)
    except SlackRateLimitedError as error:
        retry_at = current_time + timedelta(seconds=error.retry_after_seconds)
        attempt = _schedule_retry(repository, event, retry_at)
        repository.pause_pending_outbox(retry_at)
        logger.warning(
            "Slack rate-limited outbox event %s; retry attempt %s after %.1f seconds",
            event.id,
            attempt,
            error.retry_after_seconds,
        )
        return False
    except SlackDeliveryError as error:
        delay = _retry_delay(event.attempt_count)
        attempt = _schedule_retry(
            repository,
            event,
            current_time + timedelta(seconds=delay),
        )
        logger.error(
            "Slack delivery failed for outbox event %s; retry attempt %s in %s seconds: %s",
            event.id,
            attempt,
            delay,
            error,
        )
        return False

    repository.mark_outbox_published(event.id, current_time, slack_ts)
    logger.info("Delivered outbox event %s to Slack", event.id)
    return True


async def investigate_once(
    repository: SQLiteIncidentRepository,
    publisher: SlackPublisher,
    investigator: Investigator,
    now: datetime | None = None,
) -> bool:
    """Investigate one new incident and reply in the Slack thread of its first alert."""
    current_time = now or datetime.now(UTC)
    pending = repository.get_due_investigation(current_time)
    if pending is None:
        return False

    try:
        report = pending.report
        if report is None:
            report = await investigator.investigate(pending.event)
            # Saved before posting, so a Slack retry does not repeat the slow model call.
            repository.save_investigation_report(pending.incident_id, report)
        await publisher.post(report, thread_ts=pending.thread_ts)
    except Exception as error:
        # An investigation is extra help: no failure here may stop alert delivery.
        delay = (
            error.retry_after_seconds
            if isinstance(error, SlackRateLimitedError)
            else _retry_delay(pending.attempt_count)
        )
        finished = now or datetime.now(UTC)
        repository.schedule_investigation_retry(
            pending.incident_id, finished + timedelta(seconds=delay)
        )
        logger.exception("Investigation of incident %s will be retried", pending.incident_id)
        return False

    repository.mark_investigation_published(pending.incident_id, now or datetime.now(UTC))
    logger.info("Posted the investigation of incident %s to Slack", pending.incident_id)
    return True


def _schedule_retry(
    repository: SQLiteIncidentRepository,
    event: PendingOutboxEvent,
    next_attempt_at: datetime,
) -> int:
    return repository.schedule_outbox_retry(event.id, next_attempt_at)


def _retry_delay(attempt_count: int) -> int:
    return min(5 * (2 ** min(attempt_count, 6)), MAX_RETRY_DELAY_SECONDS)


async def run_worker(settings: Settings) -> None:
    if not settings.slack_bot_token or not settings.slack_alert_channel_id:
        raise RuntimeError(
            "Set SLACK_BOT_TOKEN and SLACK_ALERT_CHANNEL_ID before starting the worker"
        )

    repository = SQLiteIncidentRepository(settings.database_path)
    timeout = httpx.Timeout(10, connect=5)
    async with (
        httpx.AsyncClient(timeout=timeout) as client,
        httpx.AsyncClient(timeout=MODEL_TIMEOUT_SECONDS) as model_client,
    ):
        publisher = SlackPublisher(
            client,
            settings.slack_bot_token,
            settings.slack_alert_channel_id,
        )
        investigator = Investigator(
            load_runbooks(settings.runbook_directory),
            KubernetesEvidence(settings.kube_context) if settings.kube_context else None,
            RootCauseDrafter(model_client, settings.ollama_base_url, settings.ollama_model)
            if settings.ollama_model
            else None,
        )
        # Separate loops, so a slow model never delays an alert.
        await asyncio.gather(
            _repeat(lambda: dispatch_once(repository, publisher)),
            _repeat(lambda: investigate_once(repository, publisher, investigator)),
        )


async def _repeat(step: Callable[[], Awaitable[bool]]) -> None:
    while True:
        if not await step():
            await asyncio.sleep(POLL_INTERVAL_SECONDS)


def main() -> None:
    load_dotenv(".env")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(run_worker(Settings.from_env()))


if __name__ == "__main__":
    main()
