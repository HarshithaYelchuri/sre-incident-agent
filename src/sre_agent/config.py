import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    alertmanager_webhook_token: str | None
    database_path: str
    slack_bot_token: str | None = None
    slack_alert_channel_id: str | None = None
    runbook_directory: str = "./runbooks"
    kube_context: str | None = None
    ollama_model: str | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.environ.get("ALERTMANAGER_WEBHOOK_TOKEN")
        slack_token = os.environ.get("SLACK_BOT_TOKEN")
        slack_channel = os.environ.get("SLACK_ALERT_CHANNEL_ID")
        return cls(
            alertmanager_webhook_token=token if token else None,
            database_path=os.environ.get("SRE_AGENT_DB_PATH", "./data/sre-agent.db"),
            slack_bot_token=slack_token if slack_token else None,
            slack_alert_channel_id=slack_channel if slack_channel else None,
            runbook_directory=os.environ.get("SRE_AGENT_RUNBOOK_DIR", "./runbooks"),
            kube_context=os.environ.get("SRE_AGENT_KUBE_CONTEXT") or None,
            ollama_model=os.environ.get("OLLAMA_MODEL") or None,
            ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
        )

