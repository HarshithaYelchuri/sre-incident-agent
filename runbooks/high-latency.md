# High latency
Alerts: HighLatency, HighRequestLatency
Keywords: latency slow response time timeout p95 p99 duration

1. Check whether all pods are ready; fewer ready pods means more load on each one.
2. Look for slow database queries or timeouts to other services in the logs.
3. Check CPU throttling and recent traffic changes.
4. Ask the service owner to approve scaling out if load is the cause.
