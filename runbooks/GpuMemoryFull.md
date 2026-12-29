# GpuMemoryFull

A GPU has used more than 95 % of its memory for a minute. Not urgent: a job may fail soon with "out of memory".

## What it means

Many AI programs reserve almost all GPU memory on purpose, so this can be normal. It matters if jobs fail, or if nobody expected it.

The platform does nothing. The GPU is healthy.

## Check first

1. Which node and GPU? Read the alert labels `hostname` and `gpu`.
2. Who uses it? `kubectl get pods -A --field-selector spec.nodeName=<node>`, and on the node `nvidia-smi` (process list).
   Good: one expected job. Bad: no job, or a process that belongs to no pod.
3. Does the job fail? `kubectl logs <pod> -n <namespace> --tail=50`
   Bad: `out of memory`.

## Fix

1. Expected job, no errors: nothing to do. Tell the owner.
2. The job fails: the owner has to use a smaller batch or model, or more GPUs.
3. A process without a pod: find its parent on the node, and stop it after checking with its owner.

## Confirm

1. Memory use falls below 95 %. The alert clears about a minute later (61 s when measured).

## Do not

- Do not kill a process only because the memory is full.
