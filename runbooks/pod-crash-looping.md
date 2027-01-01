# Pod crash looping
Alerts: KubePodCrashLooping, PodCrashLooping
Keywords: crash crashloopbackoff restart restarting exit container start startup

1. Read the exit code and the logs of the previous container run.
2. Check for a missing environment variable, secret or config map.
3. Check whether the image or configuration changed just before the first restart.
4. If a rollout matches the start time, ask the service owner to approve a rollback.
