# High error rate
Alerts: HighErrorRate, ServiceErrorBudgetBurn
Keywords: error rate 5xx 500 failures requests exceptions

1. Check whether a new version was rolled out shortly before the alert.
2. Read the newest error lines from the service and note the first failing dependency.
3. Check that the database and downstream services it calls are healthy.
4. If a rollout matches the start time, ask the service owner to approve a rollback.
