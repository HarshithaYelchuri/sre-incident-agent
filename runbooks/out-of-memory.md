# Container out of memory
Alerts: ContainerOOMKilled, HighMemoryUsage
Keywords: memory oom oomkilled killed limit leak heap 137

1. Confirm the last exit reason is OOMKilled (exit code 137).
2. Compare the memory limit with normal usage for this service.
3. Check whether traffic or a new version raised memory use.
4. Ask the service owner to approve a higher limit or a rollback; a restart only hides a leak.
