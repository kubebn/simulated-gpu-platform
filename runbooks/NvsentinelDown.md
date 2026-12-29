# NvsentinelDown

An NVSentinel component is not fully running, so GPU faults may go unhandled. Urgent: GPUs can fail with no cordon and no drain.

## What it means

The alert fires when, for 1 minute, an NVSentinel Deployment has no available pod, a DaemonSet has fewer ready pods than wanted, a DaemonSet that should run has no pods, or the fault-quarantine or node-drainer Deployment does not exist. It fires about 2 minutes after the failure. Read the alert labels `deployment` or `daemonset` for the name. The DaemonSet `syslog-health-monitor-kata` has no pods by design.

GPUs and workloads are not affected by the outage itself. But no new cordon or drain happens. Nodes already cordoned stay cordoned. With fault-quarantine down, a recovered node is not uncordoned.

## Check first

1. What is not running?
   `kubectl get deployments,daemonsets -n nvsentinel`
   Good: `READY` equals the wanted number. Bad: `0/1`, or a DaemonSet with fewer ready than desired, or a missing line.
2. Why?
   `kubectl get pods -n nvsentinel -o wide`
   Bad: `ImagePullBackOff`, `CrashLoopBackOff`, `Pending`, `Error`.
3. Details.
   `kubectl describe pod -n nvsentinel <pod>` (read Events)
   `kubectl logs -n nvsentinel <pod> --previous --tail=50`
4. Was it scaled to 0 or deleted? Deployment with `0/0`: someone scaled it. Deployment missing: someone deleted it or a deploy failed.
5. One DaemonSet pod missing on one node: `kubectl get pods -n nvsentinel -o wide --field-selector spec.nodeName=<node>`. Is the node `NotReady` or tainted?

## Fix

1. Scaled to 0: `kubectl scale deployment/<name> -n nvsentinel --replicas=1`, then `kubectl rollout status deployment/<name> -n nvsentinel --timeout=180s`.
2. Deployment missing: redeploy NVSentinel with your normal release tooling (`helm status nvsentinel -n nvsentinel` shows the release state).
3. Image cannot be pulled: check the image name and tag in the pod Events, the registry and the pull secret. Fix the release values and redeploy.
4. Crash loop: read the previous logs. A node-level cause (for example DCGM not reachable) is in GpuMetricsLost.md. Otherwise restart once (`kubectl rollout restart deployment/<name> -n nvsentinel`). If it crashes again, keep the logs and escalate.
5. While it is down, check GPU health by hand: `kubectl get nodes`, `kubectl get nodehealths`, and the GPU alerts in the alert list. Cordon a node yourself if you see a fault.

## Confirm

1. `kubectl get deployments,daemonsets -n nvsentinel` shows all as ready.
2. The alert clears about 1 minute after the pods are ready. Recovery after a scale-up took under 2 minutes when measured.
3. Faults that happened while it was down are reported again once it runs. Check `kubectl get nodehealths` and GpuNodeQuarantined.

## Do not

- Do not ignore other alerts because this one is "only monitoring". With NVSentinel down, a bad GPU keeps receiving work.
- Do not delete the `circuit-breaker` ConfigMap or the NodeHealth objects to "clean up". They hold the state that NVSentinel needs when it starts again.
