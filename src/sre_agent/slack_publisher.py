from typing import Any

import httpx

SLACK_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"


class SlackDeliveryError(RuntimeError):
    pass


class SlackRateLimitedError(SlackDeliveryError):
    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Slack rate limit reached")


class SlackPublisher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        channel_id: str,
    ) -> None:
        self.client = client
        self.bot_token = bot_token
        self.channel_id = channel_id

    async def publish(self, event: dict[str, Any]) -> str | None:
        return await self.post(format_alert_message(event))

    async def post(self, text: str, thread_ts: str | None = None) -> str | None:
        """Post plain text and return the Slack message timestamp."""
        message = {
            "channel": self.channel_id,
            "text": _escape(text),
            "mrkdwn": False,
            "parse": "none",
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if thread_ts:
            message["thread_ts"] = thread_ts
        try:
            response = await self.client.post(
                SLACK_POST_MESSAGE_URL,
                headers={"Authorization": f"Bearer {self.bot_token}"},
                json=message,
            )
        except httpx.HTTPError as error:
            raise SlackDeliveryError("Slack request failed") from error

        if response.status_code == 429:
            raise SlackRateLimitedError(_retry_after(response))
        if response.is_error:
            raise SlackDeliveryError(f"Slack returned HTTP {response.status_code}")

        try:
            result = response.json()
        except ValueError as error:
            raise SlackDeliveryError("Slack returned invalid JSON") from error
        if not isinstance(result, dict):
            raise SlackDeliveryError("Slack returned an invalid response")
        if result.get("ok") is not True:
            error_code = result.get("error", "unknown_error")
            if error_code == "ratelimited":
                raise SlackRateLimitedError(_retry_after(response))
            raise SlackDeliveryError(f"Slack rejected the message: {error_code}")
        return result.get("ts")


def format_alert_message(event: dict[str, Any]) -> str:
    status = event["status"]
    if status not in {"firing", "resolved"}:
        raise ValueError(f"Unsupported alert status: {status}")

    lines = [
        f"ALERT {status.upper()}",
        f"Alert: {_single_line(event['alertname'], 256)}",
        f"Service: {_single_line(event['service'], 256)}",
        f"Environment: {_single_line(event['environment'], 256)}",
        f"Severity: {_single_line(event['severity'], 64)}",
        f"Summary: {_single_line(event['summary'], 2000)}",
        f"Incident ID: {_single_line(event['incident_id'], 64)}",
    ]
    return "\n".join(lines)


def _escape(text: str) -> str:
    """Stop alert or log text such as <!channel> from acting as a Slack mention."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _single_line(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After")
    try:
        return max(float(value), 1.0) if value is not None else 60.0
    except ValueError:
        return 60.0
