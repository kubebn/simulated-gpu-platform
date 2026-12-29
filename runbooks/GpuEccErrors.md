# GpuEccErrors

A GPU has uncorrectable (double-bit) memory errors. The memory is damaged. Urgent: the node should already be cordoned.

## What it means

The alert fires at once when the volatile double-bit ECC counter of any GPU is above 0. Results of jobs on that GPU may be wrong or the jobs may crash.

NVSentinel sees this. It sets the node condition `GpuMemWatch`, cordons the node (about 18 s) and drains it. Workloads move to other nodes. GpuNodeQuarantined fires too. Nothing repairs the GPU by itself.

## Check first

1. Which node and GPU? Read the alert labels `hostname` and `gpu`.
2. Is the node cordoned and is the condition set?
   `kubectl get node <node>`
   `kubectl get node <node> -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}'`
   Good: `SchedulingDisabled` and `GpuMemWatch`. Bad: not cordoned. Then cordon it: `kubectl cordon <node>`, and check GpuBreakerTripped.
3. What does the open fault say?
   `kubectl describe nodehealth <node>`
   Read the error code and the recommended action.
4. What does the GPU say?
   `kubectl exec -n gpu-operator <dcgm-pod> -- dcgmi diag -r 2 -i <gpu>` (find the DCGM pod with `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-dra -o wide`).
   On the node: `nvidia-smi -q -d ECC,ROW_REMAPPER -i <gpu>`.
   Bad: double-bit errors above 0, or a remapping that failed or is pending.

## Fix

1. Check that the drain is finished: `kubectl get pods -A --field-selector spec.nodeName=<node>`. Only DaemonSet pods should remain.
2. Reset the GPU (`nvidia-smi --gpu-reset -i <gpu>`) or reboot the node. This clears the volatile counter and applies a pending row remap.
3. If the error comes back after the reset, or the remap fails: the memory is bad. Keep the node cordoned. Open a vendor case (RMA) with the serial number and `nvidia-smi -q` output.
4. Do not return the node to service before DCGM diag passes.

## Confirm

1. `dcgmi` and `nvidia-smi -q -d ECC` show 0 volatile double-bit errors.
2. The condition `GpuMemWatch` is gone and NVSentinel uncordons the node. When measured, this took 24 s after the GPU was healthy.
3. The alert clears about 1.5 minutes after the counter is 0 (91 s when measured).

## Do not

- Do not uncordon the node by hand while `GpuMemWatch` is `True`.
- Do not put the GPU back to work because the counter reset after a reboot. Run the diag first. A GPU that fails twice goes to the vendor.
