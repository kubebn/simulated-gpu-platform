# GpuThrottled

A GPU has been slowing itself down for most of the last minutes, because of heat or power. Not urgent for one GPU. Urgent if several nodes are affected.

## What it means

The alert fires when a GPU spent more than half of the time below its normal clock speed. It needs about 3 minutes to fire. Jobs on this GPU run slower, and a multi-GPU job is as slow as its slowest GPU.

The platform does nothing on purpose: a slow GPU is not a broken GPU, so the node stays in service. If the temperature passes the slowdown limit, NVSentinel takes the node out of service (condition `GpuThermalMarginWatch`).

## Check first

1. Which node and GPU? Read the alert labels `hostname` and `gpu`.
2. Heat or power? On the "GPU health" dashboard, compare "Distance to the slowdown temperature" and "Board power per GPU".
   Heat: distance near 0. Power: normal temperature, power at its limit.
3. One GPU, one node or many? Sort the throttling panel by value.
   One GPU: that board. All GPUs of a node: its fans or airflow. Many nodes: cooling or power of the room.

## Fix

1. Many nodes: tell the data centre team at once.
2. All GPUs of one node: check fans, filters, blanking panels and inlet temperature.
3. One GPU by heat: plan maintenance to check its cooler. Move important jobs away first: `kubectl cordon <node>`, then `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`.
4. Power: check whether someone set a low power limit (`nvidia-smi -q -d POWER -i <gpu>` on the node). A power limit set on purpose is no fault.

## Confirm

1. The throttling panel falls to 0. The alert clears within about 3 minutes after that.

## Do not

- Do not reset the GPU. It does not cool it.
