def build_app_home_view() -> dict:
    """Build the App Home view with the agent's current capabilities."""
    return {
        "type": "home",
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "SRE incident assistant",
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "Ask about reliability concepts or draft an incident update "
                        "from details you provide. The model runs through local "
                        "Ollama; this starter cannot read production telemetry, "
                        "create incidents, or remediate systems."
                    ),
                },
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            "Use sanitized or synthetic incident details. "
                            "Do not share secrets or sensitive production data. "
                            "AI output can be inaccurate and must be verified. "
                            "Slack still stores messages in your workspace."
                        ),
                    }
                ],
            },
        ],
    }
