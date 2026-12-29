# GpuMissing

A node reports fewer GPUs than it did earlier today. A GPU has probably fallen off the bus. Urgent: act within minutes.

## What it means

The alert counts the GPUs that the DCGM exporter reports for each node. It fires when the count stays below the highest count of the last 24 hours for 30 seconds. It stops after a day even if the GPU is still missing, so finish the repair or open a case before that. The node still runs. The other GPUs and their workloads keep working. Work that needed the lost GPU has failed.

A lost GPU has no metrics, so it simply disappears from the count. When measured, the alert fired after about 2 minutes (127 s).

The platform acts only if the kernel log shows an Xid (for example Xid 79). Then NVSentinel sets the condition `SysLogsXIDError`, cordons the node within about 15 s and drains it. Without an Xid, NVSentinel sees nothing: the node is not cordoned, and new pods can still land on it.

## Check first

1. Which node, and is it cordoned?
   `kubectl get nodes`
   Good: `Ready`. Bad: `SchedulingDisabled` (NVSentinel acted, go on) or `NotReady` (the node itself is down: go to step 4).
2. Did NVSentinel see a fault?
   `kubectl get nodehealths`
   `kubectl get node <node> -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}'`
   Bad: `SysLogsXIDError` in the list. Good (for the alert, bad for you): no `Gpu*` or `SysLogs*` condition. The fault is invisible to NVSentinel, so cordon the node yourself (Fix step 1).
3. What does the driver see?
   `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-dra -o wide` to find the DCGM pod on the node, then
   `kubectl exec -n gpu-operator <dcgm-pod> -- dcgmi discovery -l`
   Good: all GPUs of this model listed (for example 8). Bad: fewer. Then also run `nvidia-smi -L` and `dmesg | grep -i xid` on the node. Xid 79 or "fallen off the bus" means the GPU is gone.
4. Is only the exporter at fault?
   `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-exporter-dra -o wide`
   Bad: not `Running`, or many restarts. If DCGM lists all GPUs and only the exporter is broken, use GpuMetricsLost.md.

## Fix

1. If the node is not cordoned: `kubectl cordon <node>`, then `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`.
2. GPU gone after an Xid: reboot the drained node. This is the safest way: it resets the GPU, and NVSentinel clears the fault by itself after a reboot.
   Only if a reboot is not possible: reset the GPU (`nvidia-smi --gpu-reset -i <gpu>`, when no process uses it). Then tell NVSentinel, because it does not notice a manual reset. Do this on the node, and only after `nvidia-smi -L` shows the GPU again:
   `echo "GPU reset executed: <GPU UUID>, success: true" | sudo tee /dev/kmsg`
3. Still missing after the reboot: power off, reseat the GPU or its baseboard connection, and boot again.
4. Still missing: open a vendor case with the serial number, the Xid line and the `nvidia-smi -q` output. Keep the node cordoned.

## Confirm

1. `dcgmi discovery -l` in the DCGM pod lists all GPUs.
2. The condition `SysLogsXIDError` is gone and NVSentinel has uncordoned the node. After a manual reset with the kernel log line, this took 5 to 17 s when measured.
3. The alert clears about a minute after the count is back to normal (56 s when measured). `kubectl get nodes` shows no `SchedulingDisabled`.

## Do not

- Do not uncordon the node by hand while `SysLogsXIDError` is still `True`. Workloads land on broken hardware again.
- Do not restart the DCGM pod to "refresh" the count. It does not bring a lost GPU back.
