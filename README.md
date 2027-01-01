# SRE Incident Agent

The project is being built as a production-oriented SRE incident coordinator for AWS/EKS. The local prototype accepts authenticated Prometheus Alertmanager webhooks, records incident state and a timeline, and uses a separate worker to deliver alerts to a configured Slack channel. For each new incident the worker also investigates: it reads Kubernetes, finds the matching runbook, and replies in the alert's Slack thread with a draft cause for a human to review.

> **Current stage:** local alert delivery and investigation are implemented. Alerts go to one configured Slack channel. Kubernetes access is read-only (`kubectl get` and `kubectl logs`), and the draft cause comes from a local Ollama model. It does not create incident channels or Jira tickets, change anything in a cluster, or deploy to AWS. A separate [Slack/Ollama assistant](sre-slack-agent/README.md) can chat and draft text, but is not part of this alert path. Do not expose the local prototype to the public internet.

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

## Investigate incidents

The worker investigates each new incident once and replies in the thread of its first alert. Every part is optional: a missing part is named in the report instead of failing it.

| Part | Turn it on with | Without it |
|---|---|---|
| Runbook | Markdown files in `runbooks/` | The report says none matches |
| Kubernetes evidence | `SRE_AGENT_KUBE_CONTEXT`, `kubectl`, and a `namespace` label on the alert | The report says why it is missing |
| Draft cause | `OLLAMA_MODEL`, with Ollama running | The report has evidence and runbook only |

Pods are matched by the alert's `pod` label, or by an `app` or `app.kubernetes.io/name` label equal to the alert's `service`. Common secret formats are redacted from evidence before it reaches the model or Slack, but redaction cannot catch every format, so use a channel where pod logs may be shared.

To try it on a local cluster with a service that really fails:

```powershell
kind create cluster --name sre-agent-demo
kubectl --context kind-sre-agent-demo apply -f demo/broken-payments.yaml
$env:SRE_AGENT_KUBE_CONTEXT = "kind-sre-agent-demo"
$env:OLLAMA_MODEL = "llama3.2"
python -m sre_agent.outbox_worker
```

Then send the test alert above with `alertname = "KubePodCrashLooping"`, an added label `namespace = "shop"`, and a new `fingerprint` and `startsAt`. Remove the cluster with `kind delete cluster --name sre-agent-demo`.

A runbook needs a `# Title` and numbered steps. `Alerts:` lists the alert names it covers; `Keywords:` is used when no runbook names the alert.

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
| `SRE_AGENT_RUNBOOK_DIR` | No | `./runbooks` | Folder of Markdown runbooks |
| `SRE_AGENT_KUBE_CONTEXT` | No | unset | kubectl context to read evidence from; never falls back to the current context |
| `OLLAMA_MODEL` | No | unset | Local model for the draft cause, for example `llama3.2` |
| `OLLAMA_BASE_URL` | No | `http://127.0.0.1:11434` | Ollama address |

Both processes also read these from a `.env` file in the folder they are started from. Variables already set in the shell win.

Keep credentials out of source control. `.env.example` contains placeholders only.

## Design and execution notes

- [Architecture diagram](.github/modernize/assessment/engines/facts/architecture-diagram.md)
- [Decision log](decisions.md)
- [Execution flow](flow.md)

The documented target is AWS with EKS, private networking, distinct workload identities, incident-channel and Jira workflows, read-only diagnostics, RAG over approved runbooks, and observable workflows. Slack alert notifications, read-only diagnostics, runbook lookup and draft causes work locally; the rest remains planned. See the [Slack assistant README](sre-slack-agent/README.md) for its separate local Ollama setup and limitations.
