# GpuNodeQuarantined

NVSentinel found a GPU fault and took the node out of service. Not an emergency by itself: the platform has already protected the workloads.

## What it means

The alert fires when NVSentinel reports one quarantined node. NVSentinel has cordoned the node and drained its pods. New pods do not land on it. Other nodes work as before. When measured, the cordon took 18 to 48 s and the workload had moved by 48 s.

Nothing repairs the node by itself (no automatic reboot or repair). NVSentinel uncordons it by itself once the fault is gone and its checks pass. When measured, this took 4 to 24 s after the fix.

## Check first

1. Which node is cordoned?
   `kubectl get nodes`
   Bad: `SchedulingDisabled`. The alert label `node` names it.
2. Why?
   `kubectl get node <node> -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}'`
   `kubectl get nodehealths`
   `kubectl describe nodehealth <node>`
   Read the condition and the error code. `GpuThermalMarginWatch` is heat. `GpuMemWatch` is uncorrectable ECC. `SysLogsXIDError` is an Xid in the kernel log.
3. Did the drain finish?
   `kubectl get pods -A --field-selector spec.nodeName=<node>`
   Good: only DaemonSet pods. Bad: stuck pods, often because of a PodDisruptionBudget (`kubectl get pdb -A`).
4. Is the breaker tripped as well?
   `kubectl get cm circuit-breaker -n nvsentinel -o jsonpath='{.data.status}'`
   Good: `CLOSED`. Bad: `TRIPPED`. Use GpuBreakerTripped.md first.

## Fix

1. `GpuThermalMarginWatch`: check cooling (fans, airflow, inlet temperature). The condition clears itself when the GPU cools.
2. `GpuMemWatch`: follow GpuEccErrors.md.
3. `SysLogsXIDError`: reboot the drained node. The condition does not clear by itself, not even after a manual GPU reset. GpuMissing.md, Fix step 2, explains both ways.
4. Stuck pods: delete them (`kubectl delete pod <pod> -n <namespace> --force --grace-period=0`) only after checking that their owner can restart them.
5. Still unclear: open a vendor case and keep the node cordoned.

## Confirm

1. The condition from step 2 is no longer `True`.
2. `kubectl get nodes` no longer shows `SchedulingDisabled`. The alert clears about a minute later (67 s when measured).
3. If the node stays cordoned after all conditions are gone, see GpuBreakerTripped.md.

## Do not

- Do not run `kubectl uncordon` while any `Gpu*` or `SysLogs*` condition is `True`. Workloads return to broken hardware.
- Do not cordon this node's neighbours "to be safe". Too many cordons at once trip the breaker.
