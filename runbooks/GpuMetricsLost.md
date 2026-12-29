# GpuMetricsLost

A node that reported GPU metrics within the last hour reports none now. You are blind on that node. Urgent: find out within minutes whether it is the node or only the monitoring.

## What it means

GpuMissing counts what a node reports, so it stays silent when a node reports nothing. This alert covers that case. It fires when the node's GPU temperature metric was present during the last hour but is absent now, for 30 seconds.

The GPUs and workloads may be fine: the cause is often the DCGM pod or the exporter pod, not the hardware. The platform does nothing by itself, because NVSentinel does not watch the exporter.

The alert stops after one hour of silence, because the node leaves the one-hour window. A quiet alert after an hour does not mean the node is fixed.

## Check first

1. Is the node up?
   `kubectl get nodes`
   Good: `Ready`. Bad: `NotReady` or missing. Then it is a node problem: use your node-down procedure.
2. Is DCGM running on that node?
   `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-dra -o wide`
   Good: `Running`, `READY` full. Bad: `Pending`, `CrashLoopBackOff`, `ImagePullBackOff`, no pod on the node.
3. Is the exporter running on that node?
   `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-exporter-dra -o wide`
   Good: `Running`, no growing restarts. Bad: `CrashLoopBackOff`. The exporter crashes until DCGM is up.
4. Why?
   `kubectl logs -n gpu-operator <pod> --tail=50` and `kubectl describe pod -n gpu-operator <pod>` (read the Events).
5. Does DCGM see the GPUs?
   `kubectl exec -n gpu-operator <dcgm-pod> -- dcgmi discovery -l`
   Good: 8 GPUs. Bad: error or fewer. Then see GpuMissing.md.

## Fix

1. DCGM pod missing or pulling the image: wait. The DCGM image is 2.86 GB and a node needs about 3 minutes to pull it. Look at the pod Events for `Pulling`.
2. DCGM pod crashed: `kubectl delete pod -n gpu-operator <dcgm-pod>`. The DaemonSet starts a new one. Then wait for the exporter to reach `Running`.
3. Exporter crash-loops while DCGM is healthy: `kubectl delete pod -n gpu-operator <exporter-pod>`.
4. Pod `Pending` with no reason: check taints and the node (`kubectl describe node <node>`). A node under repair may be intentionally out.
5. The node is gone for good (removed on purpose): no fix. Wait one hour for the alert to end.

## Confirm

1. Both pods `Running` on the node.
2. The alert clears a little over a minute after the metrics return (78 s when measured).
3. GpuMissing does not fire: the node reports 8 GPUs.

## Do not

- Do not assume the GPUs are healthy because the node is `Ready`. Check them with `dcgmi` in step 5.
- Do not delete DCGM pods on several nodes at once. Each pod pulls a large image, and a DCGM restart has cordoned healthy nodes before. The platform now waits 8 failed cycles before it reports lost DCGM, but one node at a time is still safer.
