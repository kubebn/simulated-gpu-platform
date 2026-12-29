# GpuXidError

The driver reported an Xid, a numbered GPU error. How urgent it is depends on the number.

## What it means

The alert fires when DCGM saw an Xid on a GPU within the last 2 minutes. The value is the Xid number. It ends about 2 minutes after the last Xid, **even if the fault is still there**. So look at the node, not only at the alert.

NVSentinel reads the same errors from the kernel log and acts only on some of them. When tested:

| Xid | Usual meaning | NVSentinel | Its recommended action |
|---|---|---|---|
| 48 | Double-bit memory error | Cordons and drains | Reset the GPU |
| 74 | NVLink error | Cordons and drains | Contact support |
| 79 | GPU fell off the bus | Cordons and drains | Restart the machine |
| 95 | Uncontained memory error | Cordons and drains | Reset the GPU |
| 119 | GPU system processor does not answer | Cordons and drains | Reset the GPU |
| 63 | Memory page retired or row remapped | Nothing | None |
| 94 | Contained memory error | Nothing | None |

A GPU that is completely lost reports no Xid here. GpuMissing fires instead.

## Check first

1. Which GPU and which number? Read the alert labels `hostname` and `gpu`, and the value.
2. Did NVSentinel act?
   `kubectl get nodes`
   `kubectl get nodehealths`
   Good: `SchedulingDisabled` for an Xid that needs action. Bad: the node is still in service although the table says "Cordons".
3. What does the kernel log say? On the node: `dmesg | grep -i xid`
   Good: one line. Bad: many lines, or several GPUs.
4. Did a job fail? `kubectl get pods -A --field-selector spec.nodeName=<node>`

## Fix

1. Node is cordoned: follow GpuNodeQuarantined.md.
2. Xid 63 or 94: only the job that used the memory is affected. Restart that job. If it happens again on the same GPU within a day, plan a reset, and check GpuRowRemapFailed.
3. Any other number, node not cordoned: look it up in NVIDIA's Xid catalogue. If it asks for a reset or a reboot, run `kubectl cordon <node>`, then `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`, then reboot.
4. The same Xid returns after a reboot: open a vendor case with the kernel log lines and the GPU serial number.

## Confirm

1. No new Xid lines in `dmesg` for 15 minutes.
2. `kubectl get nodehealths` shows no open fault for the node.

## Do not

- Do not take the end of this alert as proof that the GPU is healthy.
- Do not blame the hardware for every Xid. Some come from a faulty application, for example Xid 13 and 31.
