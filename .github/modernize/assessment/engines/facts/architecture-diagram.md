# Architecture Diagram

This describes the local alert-intake API, its Slack outbox worker, the separate Slack/Ollama conversation prototype, and the planned AWS/EKS target. Alert notifications now flow from the API outbox to one configured Slack channel; cloud infrastructure and Jira integration are not implemented yet.

## Application Architecture

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    AM["Prometheus Alertmanager"]
    subgraph LocalApp["Local FastAPI application"]
        API["Alert webhook and health routes"]
        Auth["Bearer token validation"]
        Schema["Pydantic payload validation"]
        Ingest["Alert normalization and grouping"]
        Repo["SQLite incident repository"]
        DB[("SQLite incident timeline and outbox")]
    end
    OutboxWorker["Local outbox worker"]
    SlackWorkspace["Slack workspace"]
    Jira["Future Jira adapter"]
    subgraph SlackAssistant["Separate Slack conversation prototype"]
        Bolt["Bolt Socket Mode app"]
        Ollama["Local Ollama API"]
    end

    AM -->|"authenticated JSON webhook"| API
    API -->|"authorize request"| Auth
    API -->|"parse alert contract"| Schema
    Schema -->|"validated alert event"| Ingest
    Ingest -->|"transactional incident update"| Repo
    Repo -->|"persist state and pending work"| DB
    DB -->|"oldest pending event"| OutboxWorker
    OutboxWorker -->|"chat.postMessage"| SlackWorkspace
    OutboxWorker -.->|"future ticket actions"| Jira
    SlackWorkspace -->|"DM, mention, or reply"| Bolt
    Bolt -->|"local model request"| Ollama
    Ollama -->|"model response"| Bolt
    Bolt -->|"reply or emoji reaction"| SlackWorkspace
```

### Technology Stack Summary

| Layer | Technology | Version | Purpose |
|---|---|---|---|
| Runtime | Python | 3.11 or newer | Application runtime |
| HTTP API | FastAPI and Uvicorn | Dependency ranges in `pyproject.toml` | Webhook and health endpoints |
| Input validation | Pydantic through FastAPI | Resolved dependency version | Validate Alertmanager payloads and response shape |
| Local persistence | SQLite via Python standard library | Bundled with Python | Persist incidents, alerts, timeline, and retryable transactional outbox for local development |
| Slack delivery | HTTPX and Slack Web API | Dependency range in `pyproject.toml` | Publish outbox notifications with `chat.postMessage` |
| Tests | pytest and FastAPI TestClient | Development dependencies | API, authentication, idempotency, state transition, and health tests |
| Slack assistant | Python, Slack Bolt, Socket Mode | Python 3.12+; pinned dependencies | Separate Slack conversation prototype with an in-memory session store |
| Local model | Ollama `/api/chat` | Ollama 0.40.24; default `qwen2.5:1.5b` | Local SRE Q&A and drafts; one emoji reaction tool with bounded generation |
| Future cloud target | AWS VPC and Amazon EKS | To be selected at provisioning | Private network and managed Kubernetes runtime |
| Future incident store/queue | RDS PostgreSQL, SQS FIFO, S3 | Proposed, not implemented | Production incident state, durable event dispatch, and runbook source storage |
| Future integrations | Jira and Amazon Bedrock | Proposed, not implemented | Ticket tracking and bounded RCA drafting; richer Slack incident coordination |

### Data Storage & External Services

The alert-intake API uses one local SQLite file as the source of truth for incident episodes, per-alert status, timeline events, and pending outbox rows. Timeline and outbox records are committed in the same transaction. A separate worker reads the oldest pending row and posts plain-text firing/resolved notifications to a configured Slack channel; failures retry with backoff. The Slack/Ollama conversation app is a separate process and is not connected to alert intake, telemetry, runbooks, or Jira. Slack messages remain subject to the workspace's normal storage and retention. The proposed AWS target replaces local SQLite with RDS PostgreSQL, dispatches outbox work through SQS FIFO, and later adds Jira and Bedrock.

### Key Architectural Decisions

- Validate webhook credentials and payload before recording any incident state.
- Process each alert's own firing/resolved status; the notification's top-level status is not used to overwrite individual alert states.
- Deduplicate the same alert lifecycle and transactionally persist its timeline/outbox records.
- Keep Slack delivery outside the webhook request; use one local outbox worker with a configured channel and retry handling.
- SQLite is a local single-process development adapter, not production storage; no EKS deployment should use it.
- Core incident processing remains deterministic. The separate Ollama assistant is limited to user-provided information and one emoji reaction tool; it cannot remediate production.

## Component Relationships

This component diagram zooms into the alert-intake API and the separate Slack delivery worker. The conversation assistant remains a separate application.

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    cSender["Alertmanager"]
    subgraph cApiLayer["API boundary"]
        cRoute["Webhook and health routes"]
        cAuth["Bearer authentication"]
        cSchema["Alertmanager schemas"]
    end
    subgraph cServiceLayer["Application logic"]
        cIngest["Alert ingestion service"]
        cGrouping["Grouping and normalization"]
    end
    subgraph cDataLayer["Persistence"]
        cRepository["SQLite incident repository"]
        cDatabase[("Incidents alerts timeline outbox")]
    end
    cWorker["Slack outbox worker"]
    cSlack["Slack Web API"]

    cSender -->|"POST webhook"| cRoute
    cRoute -->|"validate credentials"| cAuth
    cRoute -->|"parse JSON"| cSchema
    cSchema -->|"validated payload"| cIngest
    cIngest -->|"normalize each alert"| cGrouping
    cGrouping -->|"transactional batch"| cRepository
    cRepository -->|"read and write"| cDatabase
    cDatabase -->|"oldest pending event"| cWorker
    cWorker -->|"chat.postMessage"| cSlack
```

### Component Inventory

| Component | Layer | Type | Responsibility |
|---|---|---|---|
| Webhook and health routes | API | FastAPI routes | Accept Alertmanager events and expose liveness/readiness checks |
| Bearer authentication | API | Dependency | Reject requests without the configured bearer token |
| Alertmanager schemas | API | Pydantic models | Validate bounded event shape and create typed response models |
| Alert ingestion service | Application | Service | Normalize each alert and pass a batch to persistence |
| Grouping and normalization | Application | Service logic | Derive service/environment/alert grouping and summary fields |
| SQLite incident repository | Persistence | Repository | Atomically persist state, idempotent timeline events, and outbox payloads |
| Incidents alerts timeline outbox | Persistence | SQLite tables | Store current alert state, incident episodes, event history, and pending work |
| Slack outbox worker | Integration | Background worker | Retry pending alert notifications and mark successful Slack delivery |
| Slack Web API | External integration | HTTP API | Post plain-text firing and resolved notifications to the configured channel |
