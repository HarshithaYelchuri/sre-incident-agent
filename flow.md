# SRE Incident Agent - Code Flow

This file distinguishes implemented behavior from the planned AWS deployment. The local application handles authenticated Alertmanager intake, stores incident state, timeline, and outbox entries in SQLite, and uses a separate worker to deliver pending notifications to Slack and to investigate new incidents.

## 1. Input and output contract

### Input

`POST /webhooks/alertmanager` accepts an Alertmanager webhook JSON body with:

- `version`, notification `status`, and one to 100 `alerts`
- Per-alert `status`, `labels`, `annotations`, `startsAt`, optional `endsAt`, and `fingerprint`
- Optional `groupKey`
- `Authorization: Bearer <configured token>`

The notification-level status is validated but each alert's own status controls that alert's state. This matters when an Alertmanager notification groups firing and resolved alerts together.

### Output

When storage succeeds, the API returns `202 Accepted` with one receipt per alert: fingerprint, incident ID, alert status, and whether the lifecycle event was a duplicate. The response means the event is durably stored, not that Slack has already accepted the notification.

The transaction persists:

1. The current incident and alert state.
2. An append-only timeline event for a new alert lifecycle event.
3. A corresponding outbox message in the same database transaction.

The outbox worker posts firing/resolved notifications to one configured Slack channel. It also replies to the first alert of each incident with an investigation report. The API process itself has no Kubernetes, Jira, MCP, or model access. A separate Slack/Ollama conversation prototype exists under `sre-slack-agent/`; it is not connected to webhook alerts, tickets, or production telemetry.

## 2. Current source tree

```text
.
|-- src/sre_agent/
|   |-- __init__.py
|   |-- app.py
|   |-- config.py
|   |-- ingestion.py
|   |-- investigator.py
|   |-- kubernetes_evidence.py
|   |-- main.py
|   |-- outbox_worker.py
|   |-- repository.py
|   |-- root_cause.py
|   |-- runbooks.py
|   |-- schemas.py
|   `-- slack_publisher.py
|-- tests/
|   |-- test_alertmanager_api.py
|   |-- test_investigation.py
|   |-- test_kubernetes_evidence.py
|   |-- test_outbox_worker.py
|   |-- test_root_cause.py
|   `-- test_runbooks.py
|-- runbooks/
|-- demo/
|-- sre-slack-agent/
|   |-- agent/
|   |-- listeners/
|   `-- thread_context/
|-- pyproject.toml
|-- .env.example
|-- README.md
|-- decisions.md
`-- flow.md
```

## 3. Process startup

1. `python -m sre_agent.main` imports `src/sre_agent/main.py`.
2. `Settings.from_env()` in `config.py` reads `ALERTMANAGER_WEBHOOK_TOKEN` and `SRE_AGENT_DB_PATH`.
3. `create_app()` in `app.py` creates a `SQLiteIncidentRepository`; repository initialization creates or migrates the SQLite schema and parent directory.
4. Uvicorn starts the FastAPI application on `SRE_AGENT_HOST` and `SRE_AGENT_PORT`, defaulting to `127.0.0.1:8000`.
5. `GET /health/live` confirms the HTTP process responds. `GET /health/ready` executes a database health check.

### Outbox worker startup

1. In a separate process, run `python -m sre_agent.outbox_worker` with the same `SRE_AGENT_DB_PATH` as the API.
2. `Settings.from_env()` reads `SLACK_BOT_TOKEN` and `SLACK_ALERT_CHANNEL_ID`. The worker exits with a clear error if either is missing.
3. The worker opens the SQLite repository and a bounded-timeout HTTP client. It polls the oldest pending outbox event that is ready to send and sends it using Slack `chat.postMessage`.
4. A successful response with `ok: true` marks the event published. Slack errors leave it pending, increment its attempt count, and schedule a retry with exponential backoff; rate limits use the `Retry-After` header and pause every pending event.
5. Delivery is at-least-once. A crash after Slack accepts a post but before SQLite records it can cause a repeat after restart. Run one worker per SQLite database.

## 4. Firing/resolved webhook execution order

1. Alertmanager (or a local test client) sends the webhook to `/webhooks/alertmanager`.
2. FastAPI parses the JSON into `AlertmanagerWebhook` and nested `Alert` models in `schemas.py`. Unsupported status values, missing fields, excessive alert count, or oversized label/annotation values are rejected with `422`.
3. The route's `authenticate_alertmanager` dependency in `app.py` checks the bearer token using constant-time byte comparison. Missing configuration returns `503`; invalid credentials return `401`.
4. The route calls `AlertIngestionService.ingest()` in `ingestion.py`.
5. The service maps each alert to its service, environment, alert name, severity, and summary. It uses `groupKey` when available; otherwise it falls back to service/environment/alert-name grouping. The grouping key is hashed before persistence.
6. `SQLiteIncidentRepository.ingest_alerts()` in `repository.py` opens one database transaction for the full webhook and takes the write lock before reading, so simultaneous webhooks for one group share an incident.
7. For each alert, the repository finds the active incident for that grouping key or creates a new incident episode. A resolved notification without a known prior firing is still recorded as a resolved incident rather than discarded.
8. The alert row is inserted or updated by fingerprint. Incident state is derived from all alert rows mapped to that incident: it remains open while at least one is firing.
9. The repository derives a lifecycle idempotency key from fingerprint, per-alert status, `startsAt`, and `endsAt`. This check runs first: a repeated key returns the existing incident receipt without changing incident or alert state, so a late repeat cannot reopen a resolved incident.
10. For a new lifecycle event, the repository inserts a timeline event and a JSON outbox payload. Both commits atomically with the incident/alert updates.
11. The repository returns alert receipts. `app.py` serializes them into the `202` response.
12. If database work fails, the transaction rolls back and the request does not return a success response.
13. The separate worker reads the committed outbox row and formats a plain-text alert summary. `slack_publisher.py` posts it to the configured channel with `mrkdwn` disabled to avoid interpreting alert content as Slack formatting.
14. On a successful Slack API response (`ok: true`), the worker marks the row published. On delivery errors it records retry timing and moves on to other alerts. Later events for the same alert wait for the failed one, so its firing/resolved notifications remain ordered.

### Investigation

1. The webhook transaction also adds one `investigations` row per incident, when its first firing alert is stored.
2. A second loop in the worker picks the oldest row whose alert is already in Slack. It runs beside alert delivery, so a slow model never delays an alert.
3. `kubernetes_evidence.py` reads pods, ReplicaSets, warning events and recent logs with `kubectl get` and `kubectl logs`, using only the configured context. The `namespace` label is validated before it reaches the command line, and common secret formats are redacted.
4. `runbooks.py` picks the runbook that names the alert; otherwise the one sharing the most distinctive keywords with the alert and evidence, with at least two in common.
5. `root_cause.py` asks the local model for a cause with numbered evidence. Code, not the model, decides whether the evidence shows a failure: without one the model is not asked. A draft that cites no failure is dropped.
6. The report is saved, then posted as a reply in the alert's thread. A Slack failure retries the saved report without running the model again.

## 5. Separate Slack assistant execution flow

This prototype is a different process and is not triggered by the Alertmanager API:

1. Slack delivers a DM, channel mention, or supported thread reply to the Bolt listener over Socket Mode.
2. `listeners/events/app_mentioned.py` or `message.py` validates the event context, resolves the user's local conversation session, and calls `agent.run_agent()`.
3. `agent/agent.py` checks for one each of the structured `Impact`, `Current action`, and `Next update` fields. If all are present, it builds a fixed incident-update template directly from the supplied values and stores the assistant turn; it does not call Ollama. A supplied summary before the first field is included, otherwise the summary is `TBD`.
4. For general messages or incomplete incident updates, `agent/agent.py` sends the system prompt and bounded conversation history to the configured local Ollama `/api/chat` endpoint with a 512-token generation limit by default.
5. If Ollama requests the sole supported tool, the agent validates the function name and emoji argument before `agent/tools/emoji_reaction.py` uses the scoped Slack client to react to the current message. Any Qwen thinking field is kept only in the local tool-call exchange and is not sent to Slack.
6. The deterministic update or Ollama's final response is streamed back to the Slack thread. If the configured generation limit truncates a model response, the app reports the error instead of sending partial text. `agent/conversation_store.py` stores a bounded history in memory, expiring it after one hour; process restart clears that history.
7. The stop button sets an `asyncio.Event`; a pending Ollama request is cancelled.

The assistant cannot inspect logs, metrics, runbooks, Kubernetes, or create Jira tickets/channels. The user must provide sanitized incident details. Its small local model can make factual mistakes, so generated updates and analysis are drafts for human verification. Ollama model calls are local when the model service runs on the same machine, but Slack messages remain subject to Slack's normal processing and retention.

## 6. Error and health behavior

| Condition | Response |
|---|---|
| Missing or incorrect bearer token | `401 Unauthorized` |
| Webhook token not configured | `503 Service Unavailable` |
| Malformed or out-of-bounds JSON | `422 Unprocessable Entity` |
| Database readiness check fails | `503 Service Unavailable` |
| Alert and outbox are committed | `202 Accepted`; Slack delivery is asynchronous |

Slack delivery failures do not undo a successful webhook response: the outbox worker logs the failure and retries. The worker requires `SLACK_BOT_TOKEN` with `chat:write`, a channel ID, and membership in the destination channel.

The current SQLite repository is for single-process local development only. It is not suitable for a multi-replica production EKS deployment.

## 7. Next implementation flow

1. Add repository contracts/migrations for PostgreSQL and verify equivalent incident/idempotency behavior.
2. Move the local SQLite outbox to SQS FIFO with a dead-letter queue and durable bounded retries.
3. Add idempotent incident-channel and Jira adapters with service ownership configuration.
4. Move the local runbook lookup and read-only Kubernetes evidence behind the private observability MCP service, with namespace-scoped RBAC.
5. Measure draft-cause quality on a set of recorded incidents before relying on it.
6. Provision private AWS networking, EKS, RDS, SQS, S3, workload identities, secrets, and controlled egress with Terraform.
7. Add OpenTelemetry traces/metrics/log redaction, CI/CD, security checks, and end-to-end failure tests.

The agent must not have production write permissions in these phases unless a later, separately reviewed decision explicitly introduces human-approved remediation.
