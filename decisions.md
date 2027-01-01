# SRE Incident Agent - Decision Log

Decisions are marked **Confirmed** when selected by the user, **Implemented** when present in this codebase, and **Proposed** or **Deferred** when still future work. Update this log when a material choice changes.

**Last updated:** 2027-01-01

## DEC-001 - Target AWS with EKS

- **Status:** Confirmed target; infrastructure not implemented
- **Decision:** Build toward AWS and Amazon EKS.
- **Alternatives considered:** Azure/AKS, GCP/GKE, serverless.
- **Why this trade-off:** EKS directly demonstrates the managed Kubernetes, networking, and workload identity concepts in the project brief. Supporting several providers would multiply work without improving the first demonstrable outcome.
- **Consequences:** AWS resources, region, supported EKS version, and cost envelope must be selected before provisioning. Keep application integrations behind boundaries where practical.

## DEC-002 - Start with Alertmanager webhook intake

- **Status:** Implemented
- **Decision:** Use Prometheus Alertmanager's webhook JSON as the first event contract.
- **Alternatives considered:** PagerDuty, CloudWatch alarms, manual Slack commands.
- **Why this trade-off:** Alertmanager is easy to run locally and gives a repeatable, testable signal for the incident workflow.
- **Consequences:** `POST /webhooks/alertmanager` validates bounded payloads and processes each alert's own status. Other alert sources need adapters to the same internal model.

## DEC-003 - Require bearer authentication and fail closed

- **Status:** Implemented
- **Decision:** Require an `Authorization: Bearer ...` token configured with `ALERTMANAGER_WEBHOOK_TOKEN`.
- **Alternatives considered:** Network allowlisting alone, an unauthenticated private endpoint.
- **Why this trade-off:** Private routing is not authentication. The local prototype needs a clear auth boundary that can later be supplemented with network policy and stronger workload identity.
- **Consequences:** Unconfigured credentials produce `503`; missing or incorrect credentials produce `401`. The local prototype binds to loopback by default and must not be exposed publicly.

## DEC-004 - Use a local SQLite repository for the first vertical slice

- **Status:** Implemented for development only
- **Decision:** Use Python's standard-library SQLite for incident state, alert status, timeline, and outbox persistence in the local prototype.
- **Alternatives considered:** Start with local PostgreSQL/RDS immediately, or keep state only in memory.
- **Why this trade-off:** SQLite makes the alert intake behavior runnable and testable without provisioning cloud services; unlike in-memory state, it persists across restarts. It is not the production database choice.
- **Consequences:** RDS PostgreSQL with pgvector remains the proposed AWS target. Replace the repository behind the current service boundary before production; SQLite is not a supported multi-replica production store.

## DEC-005 - Persist incident updates and outbox events atomically

- **Status:** Implemented locally
- **Decision:** Store an incident timeline event and its outbox message in the same SQLite transaction.
- **Alternatives considered:** Perform Slack/Jira calls inline in the webhook request or enqueue without durable state.
- **Why this trade-off:** The webhook can acknowledge durable work without waiting on integrations, and a crash cannot leave an incident update committed without its work event.
- **Consequences:** A local worker publishes the outbox (DEC-015). The AWS version should use SQS FIFO with bounded retries and a dead-letter queue.

## DEC-006 - Deduplicate alert lifecycle events and group incidents

- **Status:** Implemented
- **Decision:** Use Alertmanager `groupKey` when supplied; otherwise group by service, environment, and alert name. Use fingerprint, status, `startsAt`, and `endsAt` to identify a repeated lifecycle event.
- **Alternatives considered:** Treat every webhook delivery as a new incident or group all alerts for a service together.
- **Why this trade-off:** Retries should not create repeated timeline/outbox work, while including alert name avoids combining every unrelated problem for a service.
- **Consequences:** Alertmanager group keys are hashed before persistence. Grouping policy may need adjustment based on real alert labels and incident ownership rules.

## DEC-007 - Keep incident actions deterministic and use a local model for the separate Slack prototype

- **Status:** Implemented for the separate Slack conversation prototype; planned for core incident workflows
- **Decision:** Keep the alert-intake API's state changes, deduplication, and future integration calls in ordinary application code. Use local Ollama only in the separate Slack assistant for reliability Q&A and drafts based on user-provided evidence.
- **Alternatives considered:** Let an autonomous model choose arbitrary tools and take production actions.
- **Why this trade-off:** Deterministic actions are easier to audit, test, retry, and constrain during incidents.
- **Consequences:** The Slack assistant is not connected to the alert webhook, production telemetry, Jira, or runbooks. It has only a limited emoji-reaction tool and no remediation permissions. Core RCA must remain an evidence-backed, human-reviewed draft.

## DEC-008 - Defer a custom UI in favor of Slack and Jira

- **Status:** Slack conversation prototype and alert-channel notifications implemented; full incident workflow proposed
- **Decision:** Use Slack as the responder workspace and Jira as the durable ticket; do not build a custom UI for v1.
- **Alternatives considered:** A custom dashboard, Slack only, or Jira only.
- **Why this trade-off:** The desired incident workflow already centers on those tools; an additional interface would delay the core response path.
- **Consequences:** The API exposes health endpoints and the alert webhook; a separate worker posts firing/resolved notifications to one configured Slack channel. The assistant does not coordinate incidents, create channels, or create Jira tickets; richer Slack/Jira workflows and their integration testing remain future work.

## DEC-009 - Separate cloud workload identities and keep MCP read-only

- **Status:** Proposed
- **Decision:** Run API, workflow worker, outbox relay, and MCP as separate Kubernetes workloads with distinct service accounts and AWS identities. MCP should expose only allowlisted read-only diagnostics.
- **Alternatives considered:** One broad IAM role, cluster-admin, direct model access to Kubernetes, unrestricted shell tools.
- **Why this trade-off:** Separate identities improve attribution and reduce blast radius; read-only tools are appropriate for the first SRE agent.
- **Consequences:** Use EKS Pod Identity or another supported workload identity mechanism, least-privilege IAM, namespace-scoped Kubernetes RBAC, short-lived service identity, and NetworkPolicy. Do not grant `delete`, `exec`, secret reads, or cluster-admin.

## DEC-010 - Use Python and FastAPI

- **Status:** Implemented
- **Decision:** Use Python 3.11+ and FastAPI for the webhook/API service.
- **Alternatives considered:** Node.js/TypeScript, Go, a framework-specific agent runtime.
- **Why this trade-off:** Python has a mature ecosystem for AWS, AI, MCP, and observability, while FastAPI provides request validation and OpenAPI with a small footprint.
- **Consequences:** Pin dependency ranges in `pyproject.toml`; CI runs lint and tests on every pull request; add a lockfile before deployment.

## DEC-011 - Bind local development to loopback

- **Status:** Implemented
- **Decision:** Default the development server to `127.0.0.1`.
- **Alternatives considered:** Bind to all interfaces by default.
- **Why this trade-off:** This prototype has no production ingress, rate limiting, or cloud network controls; loopback avoids accidental LAN/public exposure.
- **Consequences:** A container deployment will explicitly configure its internal bind address and remain behind private ingress. Do not change the local default casually.

## DEC-012 - Protect incident evidence and bound operational cost

- **Status:** Proposed
- **Decision:** Encrypt persisted data and connections, redact logs, set retention, add a budget alarm, and document teardown before cloud provisioning.
- **Alternatives considered:** Indefinite raw-log/prompt retention or leaving development infrastructure running.
- **Why this trade-off:** Incident records and runbooks can be sensitive; EKS, NAT, and managed databases can also incur ongoing cost.
- **Consequences:** Cloud data classification, retention periods, KMS design, cost estimate, and teardown runbook are required before a non-local environment is created.

## DEC-013 - Run the Slack assistant on local Ollama

- **Status:** Implemented in the separate Slack assistant; qwen2.5 downloaded and adapter smoke-tested
- **Decision:** Call Ollama's local `/api/chat` endpoint with a configurable model, defaulting to `qwen2.5:1.5b`; do not configure a hosted model API key.
- **Alternatives considered:** Claude API, other hosted model APIs, qwen3:4b, or no model-assisted chat.
- **Why this trade-off:** Local inference avoids per-request model API charges and keeps model prompts on the student's machine. qwen2.5:1.5b supports tool calls, is about 986 MB, and should use less memory than qwen3:4b. The trade-off is lower model capability; a smoke response confused the SLI and SLO acronyms, confirming that output is not authoritative.
- **Consequences:** Ollama 0.40.24, qwen3:4b, and qwen2.5:1.5b are installed locally; qwen2.5:1.5b is the default. Slack messages still pass through Slack and its workspace retention; model inference is local. Generation is bounded to 512 tokens by default, and the model gets one constrained emoji tool with no broad Slack MCP or production permissions. Human verification and approved-runbook RAG are required before relying on any incident analysis.

## DEC-014 - Format complete incident updates deterministically

- **Status:** Implemented in the Slack assistant
- **Decision:** When a message contains exactly one each of `Impact`, `Current action`, and `Next update`, render those fields with a fixed template instead of asking the language model to rewrite them. Use any incident summary before the first field; use `TBD` if none is supplied.
- **Alternatives considered:** Rely only on the system prompt, or ask the model to produce the complete update.
- **Why this trade-off:** The small local model paraphrased `TBD`, added an unsupported condition for the next update, and sometimes answered conversationally. Deterministic formatting makes complete, structured updates predictable and testable.
- **Consequences:** Complete structured updates do not make an Ollama request. The model still handles general conversation and incomplete updates; its other outputs remain drafts that require human verification. This formatter does not connect to alerts or supply missing incident evidence.

## DEC-015 - Deliver Alertmanager events through a local Slack outbox worker

- **Status:** Implemented for the local prototype
- **Decision:** Keep webhook ingestion and its SQLite transaction independent of Slack availability. A separate, single-instance worker reads the oldest pending outbox event and posts a plain-text notification to one configured Slack channel using `chat.postMessage`.
- **Alternatives considered:** Call Slack synchronously inside the webhook request, send from an in-process background task, or defer Slack delivery until the AWS/SQS deployment.
- **Why this trade-off:** The existing transactional outbox gives a durable handoff and avoids making Alertmanager retries depend on Slack response time. A separate worker keeps Slack credentials out of the API process and can be exercised locally without cloud infrastructure.
- **Consequences:** Configure `SLACK_BOT_TOKEN` and `SLACK_ALERT_CHANNEL_ID` for the worker and keep the bot in that channel. Retries use exponential backoff and Slack's `Retry-After`. A failing event holds back only later events for the same alert and is never dropped, so an outage or bad token cannot lose alerts; a permanently rejected event keeps retrying every five minutes and logging an error. Delivery is at-least-once, so a crash after a successful post but before database acknowledgement can cause a duplicate. Run one worker per SQLite database. This does not yet create channels or Jira tickets. DEC-016 adds investigations.

## DEC-016 - Investigate new incidents in the worker, with code guarding the model

- **Status:** Implemented for the local prototype
- **Decision:** For each new incident, collect read-only Kubernetes evidence, find a runbook, and ask a local model for a draft cause. Post the result as a reply in the alert's thread. Code decides whether the evidence shows a failure and rejects drafts that cite none.
- **Alternatives considered:** Let the model choose its own tools; build PostgreSQL, SQS and the MCP service first; use embeddings and a vector store for runbooks.
- **Why this trade-off:** In a trial, llama3.2 and qwen2.5:1.5b both named the cause when the evidence showed one, and both invented a cause for a healthy service, so a prompt alone is not enough. Keyword matching is explainable and sufficient for a handful of runbooks; embeddings are worth adding when there are many.
- **Consequences:** Failure detection uses word patterns, so an unusual failure message can mean no draft; the evidence is still shown. Read-only access is enforced only by the commands the code runs, so give the kubectl context a read-only role before using a shared cluster. Redaction covers common secret formats, not all. Drafts took about 20 to 40 seconds on a laptop CPU.
