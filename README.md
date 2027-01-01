# SRE Incident Agent

The project is being built as a production-oriented SRE incident coordinator for AWS/EKS. The local prototype accepts authenticated Prometheus Alertmanager webhooks, records incident state and a timeline, and uses a separate outbox worker to deliver alerts to a configured Slack channel.

> **Current stage:** local Alertmanager-to-Slack alert delivery is implemented. The worker posts firing and resolved notifications to one configured Slack channel using the Slack Web API. It does not create incident channels or Jira tickets, call an LLM for incoming alerts, query Kubernetes, or deploy to AWS. A separate [Slack/Ollama assistant](sre-slack-agent/README.md) can chat and draft text, but is not part of this alert path. Do not expose the local prototype to the public internet.

## Run locally

Requires Python 3.11 or newer.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
$env:ALERTMANAGER_WEBHOOK_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:SRE_AGENT_DB_PATH = ".\data\sre-agent.db"
python -m sre_agent.main
```

The development server binds to `127.0.0.1:8000`. Keep it local; private AWS networking and ingress are later deployment work.

Run the lint check and test suite:

```powershell
ruff check src tests
python -m pytest
```

GitHub Actions runs these checks, and the Slack assistant's own, on every pull request and on pushes to `main`.

## Send a test alert

In another PowerShell window, set the same token used by the server, then send a sample firing event:

```powershell
$headers = @{ Authorization = "Bearer $env:ALERTMANAGER_WEBHOOK_TOKEN" }
$body = @{
  version = "4"
  groupKey = "{}:{alertname=`"HighErrorRate`"}"
  status = "firing"
  alerts = @(
    @{
      status = "firing"
      labels = @{
        alertname = "HighErrorRate"
        service = "payments"
        environment = "local"
        severity = "page"
        instance = "payments-1"
      }
      annotations = @{ summary = "Payments error rate is high" }
      startsAt = "2026-12-18T10:00:00Z"
      endsAt = "0001-01-01T00:00:00Z"
      fingerprint = "payments-high-error-rate-1"
    }
  )
} | ConvertTo-Json -Depth 8
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/webhooks/alertmanager" `
  -Headers $headers -ContentType "application/json" -Body $body
```

The endpoint responds with `202 Accepted` after persistence succeeds. Retrying the same alert lifecycle returns the same incident ID and marks the result as a duplicate. Alert-level status is used even when a notification contains a mix of firing and resolved alerts.

## Deliver alerts to Slack

The API persists each new alert lifecycle event in the same SQLite database as the incident state. A separate worker polls that database and posts notifications to one Slack channel. The webhook returns `202 Accepted` once the event is durably stored; Slack delivery happens asynchronously and is retried if Slack is unavailable.

1. In Slack, choose a channel for synthetic incident notifications and invite `sre-slack-agent` to it with `/invite @sre-slack-agent`.
2. Copy the channel ID from the channel details. In the Slack app settings, copy the **Bot User OAuth Token** (`xoxb-...`) from **OAuth & Permissions**. Do not paste the token into chat or commit it.
3. In a separate PowerShell window, from the project root, activate the environment and enter the token without echoing it:

   ```powershell
   Set-Location D:\srp
   .\.venv\Scripts\Activate.ps1
   $secure = Read-Host "Slack bot token" -AsSecureString
   $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
   try {
       $env:SLACK_BOT_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
   } finally {
       [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
   }
   $env:SLACK_ALERT_CHANNEL_ID = "C0123456789"
   $env:SRE_AGENT_DB_PATH = ".\data\sre-agent.db"
   python -m sre_agent.outbox_worker
   ```

   Replace the example channel ID with your actual channel ID. Keep this worker terminal running. It needs the **same `SRE_AGENT_DB_PATH`** as the API process.

4. With the API running in another terminal, send the synthetic firing alert above, then send a resolved event (change both `status` values to `"resolved"` and give `endsAt` a current UTC timestamp). New lifecycle events should appear in the configured channel.

The app already has the `chat:write` bot scope. The bot must be a member of the destination channel. The worker retries delivery with backoff and honors Slack's `Retry-After` header when rate limited. It is an at-least-once local prototype: if the worker stops after Slack accepts a message but before it records delivery, that event could be posted again after restart. Run only one worker per SQLite database.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/webhooks/alertmanager` | Authenticated Alertmanager intake |
| `GET` | `/health/live` | Process liveness |
| `GET` | `/health/ready` | Storage readiness |

Interactive API docs are available at `/docs` while the local server is running.

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `ALERTMANAGER_WEBHOOK_TOKEN` | Yes for webhook requests | unset | Expected bearer token; requests fail closed if unset |
| `SRE_AGENT_DB_PATH` | No | `./data/sre-agent.db` | SQLite file used for local development |
| `SRE_AGENT_HOST` | No | `127.0.0.1` | Local server bind address |
| `SRE_AGENT_PORT` | No | `8000` | Local server port |
| `SLACK_BOT_TOKEN` | Yes for worker | unset | Slack bot token with `chat:write`; read by the outbox worker only |
| `SLACK_ALERT_CHANNEL_ID` | Yes for worker | unset | Channel ID where alert notifications are posted |

Keep credentials out of source control. `.env.example` contains placeholders only.

## Design and execution notes

- [Architecture diagram](.github/modernize/assessment/engines/facts/architecture-diagram.md)
- [Decision log](decisions.md)
- [Execution flow](flow.md)

The documented target is AWS with EKS, private networking, distinct workload identities, incident-channel and Jira workflows, read-only diagnostics, RAG over approved runbooks, and observable workflows. Apart from basic Slack alert notifications, these capabilities remain planned. See the [Slack assistant README](sre-slack-agent/README.md) for its separate local Ollama setup and limitations.
