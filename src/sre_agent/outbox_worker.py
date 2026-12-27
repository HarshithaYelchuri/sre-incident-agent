import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx

from .config import Settings
from .repository import PendingOutboxEvent, SQLiteIncidentRepository
from .slack_publisher import (
    SlackDeliveryError,
    SlackPublisher,
    SlackRateLimitedError,
)

logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 2
MAX_RETRY_DELAY_SECONDS = 300


async def dispatch_once(
    repository: SQLiteIncidentRepository,
    publisher: SlackPublisher,
    now: datetime | None = None,
) -> bool:
    current_time = now or datetime.now(UTC)
    event = repository.get_oldest_pending_outbox()
    if event is None or (
        event.next_attempt_at is not None and event.next_attempt_at > current_time
    ):
        return False

    try:
        await publisher.publish(event.payload)
    except SlackRateLimitedError as error:
        attempt = _schedule_retry(
            repository,
            event,
            current_time + timedelta(seconds=error.retry_after_seconds),
        )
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

    repository.mark_outbox_published(event.id, current_time)
    logger.info("Delivered outbox event %s to Slack", event.id)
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
    async with httpx.AsyncClient(timeout=timeout) as client:
        publisher = SlackPublisher(
            client,
            settings.slack_bot_token,
            settings.slack_alert_channel_id,
        )
        while True:
            delivered = await dispatch_once(repository, publisher)
            if not delivered:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(run_worker(Settings.from_env()))


if __name__ == "__main__":
    main()
