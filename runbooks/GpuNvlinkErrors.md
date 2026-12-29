# GpuNvlinkErrors

A GPU has more than 1 NVLink error per second. The link between GPUs is unreliable. Not urgent for the node, but multi-GPU jobs on it may slow down or fail.

## What it means

The alert adds the CRC, recovery and replay error counters of one GPU. It fires when the rate over 2 minutes stays above 1 per second for 30 seconds. The counters are per GPU, not per link. When measured, the alert came after about 2 minutes (119 s).

NVSentinel does not see NVLink errors. The platform has done nothing: the node is not cordoned, no condition is set, and workloads keep running on it.

## Check first

1. Which node and GPU? Read the alert labels `hostname` and `gpu`.
2. Is the rate still high or was it a burst?
   Look at the alert graph, or ask your metrics query for `rate(DCGM_FI_DEV_NVLINK_CRC_ERROR_TOTAL{hostname="<node>"}[2m])`.
   Good: falling to 0. Bad: steady above 1.
3. Which links?
   `kubectl exec -n gpu-operator <dcgm-pod> -- dcgmi nvlink -e -g <gpu>` (find the pod with `kubectl get pods -n gpu-operator -l app=nvidia-dcgm-dra -o wide`).
   Good: all counters 0 or flat. Bad: counters rising on the same links.
4. Is a job suffering?
   `kubectl get pods -A --field-selector spec.nodeName=<node> -o wide`. Ask the job owner about slow collectives or NCCL errors.

## Fix

1. Short burst that ended: watch for 15 minutes. No action if the rate stays at 0.
2. Steady errors: move the work off first. `kubectl cordon <node>`, then `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`. Warn the job owners.
3. Reseat the GPU baseboard or NVLink cables or modules on the node. Reboot the node.
4. If the same links err again after the reseat: open a vendor case with the `dcgmi nvlink -e` output.

## Confirm

1. The counters stop rising: run `dcgmi nvlink -e -g <gpu>` twice, a minute apart.
2. The alert clears about 2.5 minutes after the errors stop (150 s when measured), because the rate looks back 2 minutes.
3. Only then uncordon: `kubectl uncordon <node>`.

## Do not

- Do not wait for NVSentinel to cordon the node. It never will for this fault.
- Do not uncordon the node while counters still rise.
