# GpuAllocatedIdle

A pod has held a GPU for 30 minutes without using it. Not urgent: it costs money and blocks others.

## What it means

The GPU is reserved for the pod in the alert, and its utilisation was 0 the whole time. Common reasons: a notebook left open, a job that waits for data, or a job that hangs.

The platform does nothing. The GPU is healthy.

## Check first

1. Who holds it? Read the alert labels `exported_namespace` and `exported_pod`.
   `kubectl get pod <pod> -n <namespace> -o wide`
2. Is it doing something else? `kubectl logs <pod> -n <namespace> --tail=50`
   Good: it loads data or compiles. Bad: no new lines for a long time.
3. Is anyone waiting for a GPU? `kubectl get pods -A --field-selector status.phase=Pending`

## Fix

1. Ask the owner first.
2. A hanging job: the owner restarts it.
3. Forgotten notebook: the owner stops it, which frees the GPU.

## Confirm

1. The pod is gone or uses the GPU. The alert clears within about 2 minutes.

## Do not

- Do not delete another team's pod without asking. It may hold unsaved work.
