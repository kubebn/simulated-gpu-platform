# GpuBreakerTripped

The NVSentinel circuit breaker has tripped. It neither cordons nor uncordons nodes until a person resets it. Urgent: new GPU faults go unhandled, and recovered nodes stay cordoned.

## What it means

The breaker trips when two nodes are out of service and one more event arrives, for example a third faulty node (this is the limit for up to 20 GPU nodes). This protects the cluster from a wrong signal that would cordon everything.

While it is tripped, NVSentinel ignores all health events, healthy ones too. Nodes already cordoned stay cordoned. Workloads keep running where they are. The breaker never resets itself.

## Check first

1. State of the breaker.
   `kubectl get cm circuit-breaker -n nvsentinel -o jsonpath='{.data.status}'`
   Bad: `TRIPPED`. Good: `CLOSED`.
2. Which nodes are cordoned?
   `kubectl get nodes`
   Look for `SchedulingDisabled`.
3. Why? For each node:
   `kubectl get node <node> -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}'`
   `kubectl get nodehealths`
   Same condition on many nodes points to a shared cause (cooling, power, a bad rollout). One condition per node points to separate faults.
4. Is it still going on? Good: conditions cleared on some nodes. Bad: conditions still `True`.

## Fix

Keep this order. It was tested.

1. Repair or cool the faulty nodes (see GpuNodeQuarantined.md). Wait until their `Gpu*` and `SysLogs*` conditions are gone.
2. Uncordon the nodes that have no `Gpu*` or `SysLogs*` condition `True`: `kubectl uncordon <node>`. Leave the faulty ones cordoned.
3. Close the breaker:
   `kubectl patch configmap circuit-breaker -n nvsentinel --type merge -p '{"data":{"status":"CLOSED","cursor":"RESUME"}}'`
4. Restart fault-quarantine:
   `kubectl rollout restart deployment/fault-quarantine -n nvsentinel`
   `kubectl rollout status deployment/fault-quarantine -n nvsentinel --timeout=180s`
5. Check that the old pod is gone and only one fault-quarantine pod is left: `kubectl get pods -n nvsentinel`.

## Confirm

1. `kubectl get cm circuit-breaker -n nvsentinel -o jsonpath='{.data.status}'` prints `CLOSED`.
2. The alert clears about a minute after the restart. Allow up to 3 minutes for the rollout.
3. Watch for 15 minutes: `kubectl get nodes -w`. Nodes that still have a fault must be cordoned again. The breaker stays `CLOSED`.

## Do not

- Do not reset the breaker while nodes are still cordoned or still faulty. It trips again at once.
- Do not use `"cursor":"CREATE"` unless you want to throw away faults that arrived while it was tripped. Then cordon the faulty nodes yourself.
