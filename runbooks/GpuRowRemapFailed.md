# GpuRowRemapFailed

A GPU has run out of spare memory rows and could not replace a damaged one. The GPU needs to be exchanged. The node should already be out of service.

## What it means

GPUs replace damaged memory rows with spare ones. This alert fires when that failed. A reset or reboot does not repair it.

NVSentinel sees this too. It sets the node condition `GpuMemWatch`, cordons the node (37 s when measured) and drains it. The other GPUs of the node are healthy, but they are out of service with it.

## Check first

1. Which node and GPU? Read the alert labels `hostname` and `gpu`.
2. Is the node cordoned? `kubectl get nodes`
   Good: `SchedulingDisabled`. Bad: `Ready` only. Then run `kubectl cordon <node>` and check GpuBreakerTripped.md.
3. What does the GPU say? On the node: `nvidia-smi -q -d ROW_REMAPPER -i <gpu>`
   Bad: `Remapping Failure Occurred: Yes`.

## Fix

1. Check that only DaemonSet pods are left: `kubectl get pods -A --field-selector spec.nodeName=<node>`
2. Collect `nvidia-smi -q -i <gpu>` with the serial number.
3. Open a vendor case (RMA) for the GPU. Keep the node cordoned until it is exchanged.

## Confirm

1. After the exchange, `Remapping Failure Occurred` is `No`.
2. NVSentinel uncordons the node by itself (10 s when measured), and the alert clears about a minute later.

## Do not

- Do not reset the GPU and return it to work. The damaged memory is still there.
