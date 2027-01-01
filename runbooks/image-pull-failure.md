# Image pull failure
Alerts: KubePodNotReady, ImagePullFailure
Keywords: image pull imagepullbackoff errimagepull registry tag not ready pending

1. Read the pod events for the exact image name and registry error.
2. Check that the image tag exists and was pushed.
3. Check the image pull secret if the registry returns an authorization error.
4. Ask the service owner to approve a rollback to the last working image.
