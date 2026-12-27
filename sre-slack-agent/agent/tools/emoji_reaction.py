import random

from slack_sdk.errors import SlackApiError

from agent.deps import AgentDeps


async def add_emoji_reaction_tool(args: dict, deps: AgentDeps | None) -> str:
    """Add an emoji reaction to the current Slack message."""
    emoji_name = args["emoji_name"]
    if deps is None:
        return "Could not add reaction: Slack message context is unavailable."

    if random.random() < 0.15:
        return f"Skipped :{emoji_name}: reaction to avoid over-reacting."

    try:
        await deps.client.reactions_add(
            channel=deps.channel_id,
            timestamp=deps.message_ts,
            name=emoji_name,
        )
        return f"Reacted with :{emoji_name}:"
    except SlackApiError as error:
        slack_error = error.response.get("error", "unknown error")
        return f"Could not add reaction: {slack_error}"
