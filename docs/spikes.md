# Spike results

Run on 2026-12-28 in throwaway clusters, now deleted. All GPUs, NICs and faults are simulated.

**Machine:** Apple Silicon (arm64), 16 GB, macOS 27.0.1. **Docker Desktop** (kernel 6.10.14, 11.67 GiB VM), not OrbStack.
The first round shared the VM with another cluster. That cluster was then removed, and `hgx` was rebuilt from nothing with every approved change. Where the two rounds differ, the second one counts.

## Summary

| # | Spike | Result |
|---|---|---|
| 1 | Cilium without kube-proxy | **Pass** |
| 2 | `nvidia.com/gpu: 1` through DRA, no device plugin | **Pass**, needs one extra DeviceClass |
| 3 | Overheat, cordon, drain, recover | **Pass** with DRA |
| 4 | NICs, RDMA devices, ComputeDomain | **Pass** |
| 4b | MIG and allocation-aware memory | **Fail** through DRA, **pass** with the device plugin |
| 5 | Memory | **Pass** for `hgx`: 7.2 GiB peak, about 9.2 GiB with Holmes at its limit (calculated) |
| 6 | Holmes answers a question | **Blocked**: no AI gateway settings. Install, access limits and backend connections work |
| 7 | `aicr validate` | **Drop it**: 2 passed, 9 failed, 2 skipped |

Also passed: a modular helmfile, a 15-minute quiet baseline, and the fault behind each of experiments 1 to 6.
Not tested: experiments 7 and 8, Holmes answering, `rack` with monitoring and NVSentinel, and anything on OrbStack.

## Versions that worked together

| Component | Version |
|---|---|
| kind / Kubernetes | 0.33.0 / 1.37.0 (containerd 2.3.4) |
| Cilium | 1.20.6 |
| Mokka | 0.10.0 |
| GPU Operator | v26.7.3 in `GPUCluster` mode |
| DRA driver, DCGM, dcgm-exporter | v0.5.1, 4.7.0, 4.7.0-4.9.0 (all from the GPU Operator) |
| NVSentinel | v1.38.0, kubernetes mode |
| victoria-metrics-k8s-stack | 0.102.0 |
| HolmesGPT | 0.50.0 (started, no question asked) |
| dranet | v1.5.0 |
| helmfile / Helm | 1.9.0 / 4.3.2 |
| NVIDIA device plugin (`sharing` only) | v0.18.2 |

Cilium's docs list end-to-end testing only up to Kubernetes 1.36 (from the handoff, not re-checked). 1.37.0 worked here.

## 1. Cilium without kube-proxy

Cluster up in 24 s, Cilium in 56 s. `KubeProxyReplacement: True`, VXLAN, no kube-proxy, 0 `KUBE-SVC` rules.
DNS and ClusterIP spread 12 requests evenly over pods on 3 workers. NodePort answered on all 4 nodes.

## 2. GPUs through DRA

`GPUCluster` mode works on Mokka. The operator installs the DRA driver, DCGM and the exporter, so no separate DRA chart is needed.

- **The operator's DeviceClass has no `extendedResourceName`.** Without one, the pod stays Pending. With a small DeviceClass of our own it ran in 5 s.
- 25 GPUs requested with 24 present: 24 running, 1 Pending, no device given out twice.
- All 24 GPU UUIDs differ with `identity.derive: node`.
- **Mokka's PCI selector must be `app: nvidia-dra-driver-kubelet-plugin`.** The label in Mokka's docs does not match in this mode, and GPUs then lack PCI root and NUMA data.
- This mode sets no `nvidia.com/gpu.product` label, so dashboards must take the model from DCGM metrics.

Traps:

- The DCGM image is 2.86 GB and is pulled by every GPU node (3 min 10 s). The exporter crash-loops until DCGM is up, so `helm --wait` hit its 6-minute limit.
- Changing Mokka through Helm removes the GPU labels and restarts the GPU stack for about a minute.

## 3. Faults, drain and recovery

NVSentinel in kubernetes mode ran **without cert-manager**; its rendered chart contains no cert-manager resources.

| Fault | Seen by NVSentinel | Cordon | Recovery |
|---|---|---|---|
| Overheat (142 C) | Yes | 44-48 s, workload moved by 48 s | 4-15 s after cooling |
| Uncorrectable ECC | Yes | 18 s | 24 s after healing, no DCGM restart |
| GPU lost, no Xid | **No** (150 s) | None | - |
| GPU lost, Xid 79 through NVML only | **No** (120 s) | None | - |
| GPU lost, Xid 79 in the kernel log | Yes | 15 s, only the affected node | 14 s after healing and a reset line |
| Xid 48 in the kernel log | Yes | 3 s, only the affected node | 7 s after a reset line |
| NVLink errors | **No** (150 s) | None | - |

- **Lost GPU without an Xid:** its metrics simply disappear. An alert on fewer than 8 GPUs per node fired after 127 s.
- **Xid faults stay open after the GPU is healed.** NVSentinel waits for this line in the node's kernel log: `GPU reset executed: <GPU UUID>, success: true`. The runner must write it.
- Only one worker reads the kernel log, through a journald file mounted when the cluster is created.
- **DRA driver health check (`NVMLDeviceHealthCheck`): leave off.** One lost GPU marked all 8 on the node unschedulable, and healing did not clear it.
- **NVLink:** with the exporter's own NVLink counters switched on, an alert named the node and GPU after 119 s. These counters are per GPU, not per link. DCGM has per-link fields and they rise for the injected links, but exporting them is untested.
- **A DCGM restart cordoned two healthy nodes.** Setting `runtimeDebounce.failureThreshold: 8` stopped this (one restart tested).

### Circuit breaker, 3 GPU nodes

- With defaults, **the second node cordoned within 5 minutes trips it**, even if the first has recovered. Experiments run back to back would break each other.
- With `percentage: 0`, one fault after another is fine and two at the same time still trip it.
- It trips after two nodes are already cordoned. With all three nodes overheating, two were cordoned, the breaker tripped at 52 s and the workload kept running on the third.
- While tripped, it also blocks recovery. Resetting alone trips it again: uncordon the healthy nodes first, then reset. That order worked.

## 4. Rack scenario (gb300)

- 6 simulated RDMA devices per node. The kernel module cannot load on Docker Desktop, so Mokka uses its documented fallback.
- One claim got a GPU and a NIC on the same NUMA node, with RDMA device files in the pod.
- **ComputeDomain crashes in `GPUCluster` mode by default**, because there is no field for Mokka's substitute device list. Setting `ALT_PROC_DEVICES_PATH` through the supported `kubeletPlugin.env` field fixes it. Two nodes were Ready in about 15 s.
- Each node downloads the IMEX package from NVIDIA at first start.

Tested again on 2026-12-29 with the finished scenario: `up` took 114 s, about 4.8 GiB in use, all checks passed.

- **`ComputeDomain` Ready does not mean connected.** With a network policy that blocked the IMEX daemons from each other, the domain was still Ready. `nvidia-imex-ctl -N -j` showed 1 of 2 members connected.
- After one IMEX daemon was deleted, the domain went NotReady and was Ready again after about 4 s.

## 4b. Sharing scenario (extra check)

- **MIG through DRA fails.** 28 slices are published and scheduled, then the pod cannot start: `/proc/driver/nvidia/capabilities/.../access: no such file`.
- **Allocation-aware memory stays at 0 MiB with DRA**, for claims and for `nvidia.com/gpu`.
- A same-NUMA claim was accepted, but all 4 GPUs were on one NUMA node, so this does not prove the constraint.
- **With the device plugin, MIG works:** 2 GPUs gave 14 slices, 14 pods each got a different one, and a 15th stayed Pending. The plugin needs the privileged start script from Mokka's tests. `nvidia-smi` inside a pod still lists every slice of that GPU.
- **With the device plugin and whole GPUs, allocation-aware memory works:** 0, then 40448 MiB, then 0 after release. It stayed at 0 with MIG, so the two need separate runs.

Tested again on 2026-12-29 with the finished scenario: `up` took 63 s with MIG and 51 s with whole GPUs.

| Fault on GPU 0 | Device plugin v0.18.2 |
|---|---|
| Xid 48 (`ecc_uncorrectable`) | No reaction in 90 to 120 s |
| Xid 79 (`fallen_off_bus`) | `ERROR_GPU_IS_LOST`, every GPU of the node unhealthy, allocatable 0 within 10 s |
| `lost`, no Xid | The same |

**The kernel log outlives a cluster.** The next `hgx` cluster read these old Xids and cordoned its first worker. Xids that were closed with a reset line still cordoned and drained it for some seconds, which evicted a test pod. `up` now drops the nodes' old log entries before it installs NVSentinel.

Healing the GPU did not bring them back (checked for 15 s). A restart of the plugin did. The run was on simulated GPUs, so a real driver may report a lost GPU differently.

## 5. Memory

Sum of the kind nodes from `docker stats`:

| Setup | Memory |
|---|---|
| `hgx`, idle after 20 minutes | 7.0 GiB |
| `hgx`, peak from first install through all faults | 7.2 GiB |
| `hgx` with Holmes at its 2 GiB limit | 9.2 GiB (calculated) |
| `rack`, no DCGM, monitoring or NVSentinel | 3.8 GiB (first round) |
| `sharing`, no monitoring or NVSentinel | 1.9 GiB |

The first round showed 5.6 GiB for `hgx`, because the VM was short of memory. Trust the second figure.
First-round split by namespace: kube-system 2188 MiB (API server 952, Cilium 912), monitoring 1530, gpu-operator 475, nvsentinel 400, mokka 77.
Holmes used 346 MB idle. Not measured: Holmes while answering, and `rack` with everything on.

**Build time** for `hgx` from nothing, images included: 7 min 45 s.

### Quiet baseline

20 minutes untouched: no cordon at any time. `GroupIterationReset`, a start-up alert from the alerting service itself, fired until about 5.5 minutes in. After that nothing fired, including a full 15 minutes checked at the end.

### Monitoring findings

- One Victoria chart provides metrics, logs, the log collector and alert evaluation, ready in about 50 s.
- **The chart copies every node label onto kubelet metrics.** NFD adds about 60, which exceeds the label limit, so VictoriaMetrics silently dropped those series. Overriding `kubelet.vmScrape.spec.relabelConfigs` fixes it.
- `NodeClockNotSynchronising` and `InfoInhibitor` fire on a healthy cluster, so both rules are off. `GroupIterationReset` should be turned off too.
- Each GPU metric appears once per monitoring pod that holds a claim (3 times here). Alerts must use `max by (hostname, gpu)`.
- Grafana started without downloading plugins, by using only the built-in Prometheus data source. Logs in Grafana need another solution.

## 6. Holmes, prepared

With our own ServiceAccount it can read nodes, `default` and `nvsentinel`. It cannot read the Mokka namespace, secrets or config maps, and cannot exec, delete or patch.
Both Victoria backends answer from inside its pod. Its API accepts a JSON schema for structured answers.
The gateway model needs explicit token prices in the config, or Holmes reports its cost as 0.

**Where the simulation leaks:**

| Leak | Fix | Status |
|---|---|---|
| Node label `mokka.nvidia.com/type` | Our own label `gpu-pool` | Fixed |
| Node image list contains `nvml-mock` | kubelet `nodeStatusMaxImages: 0` | Fixed |
| Metrics from the Mokka namespace | Dropped at collection | Fixed |
| Logs from the Mokka namespace | Dropped at collection | Fixed |
| Cilium and vlagent logs mention Mokka | Filter by text at collection | Open |
| Node `spec.providerID` starts with `kind://`, and one image name contains `kindest` | Shows a local cluster, not fake GPUs. Accept, or override | Open |
| Environment variables inside GPU pods | Holmes cannot exec | Covered |

DRA objects are clean.

## 7. AICR

`operator-health` and `gpu-operator-version` passed. The failures come from what AICR expects from its own install: 7 missing namespaces, its scheduler, a ClusterPolicy, the old exporter Service name, and allocation by device plugin.
It did confirm that GPUs are usable through DRA on all three workers. Per the brief, drop it: it needs AICR to do the install.

## 8. Modular install

One helmfile installs each scenario from a list of modules, and `--state-values-set modules.monitoring=false` switches one off for a run.
It rendered correctly for all three scenarios. It was run for real on `sharing`: 72 s, and a second run was clean. `hgx` and `rack` were installed with plain Helm using the same values.

## Reading depth

Many Mokka reference pages were read as an outline only; [mokka-coverage.md](mokka-coverage.md) marks which. The vlagent page, Holmes evals and the AICR registry were also read in part.

## Configuration that worked

Copied from the files that were run. Spike settings: network policies and pod monitors were off.

### kind, hgx

```yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: hgx
networking: {disableDefaultCNI: true, kubeProxyMode: none}
kubeadmConfigPatches:
  - |
    kind: KubeletConfiguration
    nodeStatusMaxImages: 0
nodes:
  - {role: control-plane, image: "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"}
  - role: worker
    image: "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
    labels: {gpu-pool: h100}
    extraMounts: [{hostPath: ./journald-kmsg.conf, containerPath: /etc/systemd/journald.conf.d/99-kmsg.conf, readOnly: true}]
  - {role: worker, image: "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5", labels: {gpu-pool: h100}}
  - {role: worker, image: "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5", labels: {gpu-pool: h100}}
```

### journald-kmsg.conf

```ini
[Journal]
Storage=persistent
ReadKMsg=yes
```

### Cilium

```yaml
kubeProxyReplacement: true
k8sServiceHost: hgx-control-plane
k8sServicePort: 6443
ipam: {mode: kubernetes}
operator: {replicas: 1}
envoy: {enabled: false}
hubble: {enabled: false}
```

### Mokka, hgx

```yaml
gpu: {profile: h100}
identity: {derive: node}
nodeSelector: {gpu-pool: h100}
nodeAgent: {kernelLog: {enabled: true}}
nri:
  hostSys:
    pciDiscovery:
      podSelectors:
        - matchLabels: {app: nvidia-dra-driver-kubelet-plugin}
```

### Mokka, rack

```yaml
gpu: {profile: gb300}
identity: {derive: node}
nodeSelector: {mokka.nvidia.com/type: sgpu}
topology:
  enabled: true
  domains:
    - name: rack-1
      uuid: "00000000-0000-0000-0000-0000000000a1"
      cliques: [{id: 0, nodes: [rack-worker, rack-worker2]}]
    - name: rack-2
      uuid: "00000000-0000-0000-0000-0000000000b2"
      cliques: [{id: 0, nodes: [rack-worker3]}]
nri:
  hostSys:
    pciDiscovery:
      podSelectors:
        - matchLabels: {app: nvidia-dra-driver-kubelet-plugin}
        - matchLabels: {dra-driver-nvidia-gpu-component: kubelet-plugin}
```

### GPU Operator, hgx (without the metric list)

```yaml
clusterPolicy: {deployCR: false}
gpuCluster: {deployCR: true}
driver: {enabled: false}
toolkit: {enabled: false}
dcgm: {enabled: true}
dcgmExporter:
  enabled: true
  env: [{name: DCGM_EXPORTER_COLLECT_INTERVAL, value: "5000"}]
draDriver:
  computeDomains: {enabled: false}
```

Metric list, under `dcgmExporter.config` with `name: gpu-metrics` and `create: true`:

```csv
DCGM_FI_DEV_SM_CLOCK_HERTZ, gauge, SM clock frequency in hertz.
DCGM_FI_DEV_MEMORY_CLOCK_HERTZ, gauge, Memory clock frequency in hertz.
DCGM_FI_DEV_MEMORY_TEMP_CELSIUS, gauge, Memory temperature (in C).
DCGM_FI_DEV_GPU_TEMP_CELSIUS, gauge, GPU temperature (in C).
DCGM_FI_DEV_GPU_TEMP_MARGIN_CELSIUS,    gauge, Distance to the nearest GPU slowdown temperature threshold (in C).
DCGM_FI_DEV_BOARD_POWER_WATTS, gauge, Power draw (in W).
DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL, counter, GPU energy consumed since the driver was reloaded in joules.
DCGM_FI_DEV_PCIE_REPLAY_TOTAL, counter, Total number of PCIe retries.
DCGM_FI_DEV_GPU_UTIL_RATIO, gauge, GPU utilization as a ratio.
DCGM_FI_DEV_MEMORY_UTIL_RATIO, gauge, Memory utilization as a ratio.
DCGM_FI_DEV_ENC_UTIL_RATIO, gauge, Encoder utilization as a ratio.
DCGM_FI_DEV_DEC_UTIL_RATIO, gauge, Decoder utilization as a ratio.
DCGM_FI_DEV_XID_ERROR, gauge, Value of the last XID error encountered.
DCGM_FI_DEV_FB_CAPACITY_BYTES, gauge, Total framebuffer capacity in bytes.
DCGM_FI_DEV_FB_FREE_BYTES, gauge, Free framebuffer memory in bytes.
DCGM_FI_DEV_FB_USED_BYTES, gauge, Used framebuffer memory in bytes.
DCGM_FI_DEV_FB_RESERVED_BYTES, gauge, Reserved framebuffer memory in bytes.
DCGM_FI_DEV_ECC_DBE_VOL_TOTAL, counter, Total number of double-bit volatile ECC errors.
DCGM_FI_DEV_NVLINK_CRC_ERROR_TOTAL, counter, Total number of NVLink data-link CRC errors.
DCGM_FI_DEV_NVLINK_RECOVERY_TOTAL,  counter, Total number of NVLink data-link recovery errors.
DCGM_FI_DEV_NVLINK_REPLAY_TOTAL,    counter, Total number of NVLink data-link replay errors.
DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND, gauge, Total NVLink throughput across all lanes in bytes per second.
DCGM_FI_DEV_VGPU_LICENSE_STATUS, gauge, vGPU License status
DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL, counter, Number of remapped rows for uncorrectable errors
DCGM_FI_DEV_ROW_REMAP_CORRECTABLE_TOTAL, counter, Number of remapped rows for correctable errors
DCGM_FI_DEV_ROW_REMAP_FAILED, gauge, Whether remapping of rows has failed
DCGM_FI_SYSTEM_DRIVER_VERSION, label, Driver Version
DCGM_FI_PROF_GR_ENGINE_UTIL_RATIO, gauge, Ratio of time the graphics engine is active.
DCGM_FI_PROF_TENSOR_UTIL_RATIO, gauge, Ratio of cycles the tensor (HMMA) pipe is active.
DCGM_FI_PROF_DRAM_UTIL_RATIO, gauge, Ratio of cycles the device memory interface is active sending or receiving data.
DCGM_FI_PROF_PCIE_TX_BYTES,      gauge, The rate of data transmitted over the PCIe bus - including both protocol headers and data payloads - in bytes per second.
DCGM_FI_PROF_PCIE_RX_BYTES,      gauge, The rate of data received over the PCIe bus - including both protocol headers and data payloads - in bytes per second.
```

### GPU Operator, rack

```yaml
clusterPolicy: {deployCR: false}
gpuCluster: {deployCR: true}
driver: {enabled: false}
toolkit: {enabled: false}
dcgm: {enabled: false}
dcgmExporter:
  enabled: false
  env: [{name: DCGM_EXPORTER_COLLECT_INTERVAL, value: "5000"}]
draDriver:
  computeDomains: {enabled: true, kubeletPlugin: {env: [{name: ALT_PROC_DEVICES_PATH, value: /host/var/lib/nvml-mock/imex/proc-devices}]}}
```

### DeviceClass for nvidia.com/gpu

```yaml
apiVersion: resource.k8s.io/v1
kind: DeviceClass
metadata: {name: gpu-extended-resource}
spec:
  extendedResourceName: nvidia.com/gpu
  selectors:
    - cel: {expression: "device.driver == 'gpu.nvidia.com' && device.attributes['gpu.nvidia.com'].type == 'gpu'"}
```

### NVSentinel (first label its namespace resource.kubernetes.io/admin-access=true)

```yaml
global:
  gpuDraEnabled: true
  systemNodeSelector: {node-role.kubernetes.io/control-plane: ""}
  systemNodeTolerations: [{key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule}]
  datastore: {provider: kubernetes}
  k8sdatastoreCrds: {enabled: true}
  gpuHealthMonitor: {enabled: true}
  syslogHealthMonitor: {enabled: true}
  metadataCollector: {enabled: true}
  labeler: {enabled: true}
  faultQuarantine: {enabled: true}
  nodeDrainer: {enabled: true}
  faultRemediation: {enabled: false}
  janitor: {enabled: false}
  healthEventsAnalyzer: {enabled: false}
  eventExporter: {enabled: false}
  cspHealthMonitor: {enabled: false}
  mongodbStore: {enabled: false}
postgresql: {enabled: false}
podMonitor: {enabled: false}
networkPolicy: {enabled: false}
labeler: {assumeDriverInstalled: true}
gpu-health-monitor:
  dcgmFieldsMonitoring: {gpuTempLimitStoreOnly: false}
  dcgmHealthCheck:
    suppressedErrorCodes:
      - DCGM_FR_CLOCK_THROTTLE_POWER
      - DCGM_FR_CLOCKS_EVENT_POWER
      - DCGM_FR_CLOCK_THROTTLE_THERMAL
      - DCGM_FR_CLOCKS_EVENT_THERMAL
      - DCGM_FR_NVLINK_EFFECTIVE_BER_THRESHOLD
      - DCGM_FR_NVLINK_SYMBOL_BER_THRESHOLD
      - DCGM_FR_IMEX_UNHEALTHY
  dcgmConnectivity:
    runtimeDebounce:
      failureThreshold: 8
      successThreshold: 1
    startupGate:
      enabled: true
node-drainer:
  userNamespaces: [{name: "*", mode: Immediate}]
fault-quarantine:
  circuitBreaker: {enabled: true, percentage: 0}
```

### Victoria

```yaml
fullnameOverride: vm
victoria-metrics-operator:
  nodeSelector: &cp {node-role.kubernetes.io/control-plane: ""}
  tolerations: &tol [{key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule}]
vmsingle:
  spec: {retentionPeriod: 1d, nodeSelector: *cp, tolerations: *tol, storage: {resources: {requests: {storage: 2Gi}}}, resources: {requests: {cpu: 50m, memory: 128Mi}, limits: {memory: 768Mi}}}
vlsingle:
  enabled: true
  spec: {retentionPeriod: 1d, nodeSelector: *cp, tolerations: *tol, storage: {resources: {requests: {storage: 2Gi}}}, resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {memory: 512Mi}}}
vlagent:
  enabled: true
  spec: {tolerations: [{operator: Exists}], resources: {requests: {cpu: 20m, memory: 32Mi}, limits: {memory: 256Mi}}, k8sCollector: {excludeFilter: 'kubernetes.pod_namespace:=mokka'}}
vmagent:
  spec: {scrapeInterval: 15s, nodeSelector: *cp, tolerations: *tol, resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {memory: 512Mi}}, inlineRelabelConfig: [{action: drop, source_labels: [namespace], regex: mokka}, {action: drop, source_labels: [image], regex: .*nvml-mock.*}]}
vmalert:
  spec: {evaluationInterval: 15s, nodeSelector: *cp, tolerations: *tol, extraArgs: {notifier.blackhole: "true"}, resources: {requests: {cpu: 20m, memory: 32Mi}, limits: {memory: 256Mi}}}
alertmanager: {enabled: false}
grafana:
  nodeSelector: *cp
  tolerations: *tol
defaultDatasources:
  victoriametrics: {datasources: [{name: VictoriaMetrics, type: prometheus, access: proxy, uid: VictoriaMetrics, isDefault: true}]}
  victorialogs: {datasources: []}
kube-state-metrics: {nodeSelector: *cp, tolerations: *tol}
kubeProxy: {enabled: false}
kubeEtcd: {enabled: false}
kubeScheduler: {enabled: false}
kubeControllerManager: {enabled: false}
kubelet:
  vmScrape:
    spec:
      relabelConfigs:
        - sourceLabels:
            - __metrics_path__
          targetLabel: metrics_path
        - targetLabel: job
          replacement: kubelet
defaultRules:
  rules:
    NodeClockNotSynchronising:
      enabled: false
    InfoInhibitor:
      enabled: false
```

### Scrapes

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMPodScrape
metadata: {name: dcgm-exporter, namespace: monitoring}
spec:
  namespaceSelector: {matchNames: [gpu-operator]}
  selector: {matchLabels: {app: nvidia-dcgm-exporter-dra}}
  podMetricsEndpoints: [{targetPort: 9400, honorLabels: false}]
---
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMPodScrape
metadata: {name: nvsentinel, namespace: monitoring}
spec:
  namespaceSelector: {matchNames: [nvsentinel]}
  selector: {matchLabels: {app.kubernetes.io/instance: nvsentinel}}
  podMetricsEndpoints: [{targetPort: 2112}]
```

### GPU alert rules

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMRule
metadata: {name: gpu, namespace: monitoring}
spec:
  groups:
    - name: gpu
      rules:
        - alert: GpuMissing
          expr: count by (hostname) (max by (hostname, gpu) (DCGM_FI_DEV_GPU_TEMP_CELSIUS)) < 8
          for: 30s
          labels: {severity: critical}
        - alert: GpuNvlinkErrors
          expr: sum by (hostname, gpu) (max by (hostname, gpu, __name__) (rate({__name__=~"DCGM_FI_DEV_NVLINK_(CRC_ERROR|RECOVERY|REPLAY)_TOTAL"}[2m]))) > 1
          for: 30s
          labels: {severity: warning}
```

### dranet

```yaml
podLabels: {nvml-mock.nvidia.com/host-sys: "true"}
extraVolumes: [{name: host-sys, hostPath: {path: /sys}}]
extraVolumeMounts: [{name: host-sys, mountPath: /sys}]
```

### Device plugin for MIG

```yaml
# Copyright 2026 NVIDIA CORPORATION
# SPDX-License-Identifier: Apache-2.0
#
# Device plugin DaemonSet for the MIG E2E scenario. Expects the nvml-mock chart
# to be installed with gpu.mig.enabled=true, which is what makes the boards boot
# partitioned and gives the node-agent a layout to stage capabilities for.
#
# Deliberately the same DaemonSet name as device-plugin-mock.yaml: two device
# plugins advertising nvidia.com/gpu on one node would race, so this is applied
# as a replacement rather than alongside.
#
# Which means the two must select the same nodes. A node this manifest admits
# but device-plugin-mock.yaml does not keeps the partition count kubelet
# registered here with no plugin left to serve it — allocatable drops to zero
# and never recovers, because nothing re-registers the whole-GPU set.
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: nvidia-device-plugin-mock
  namespace: kube-system
spec:
  selector:
    matchLabels:
      name: nvidia-device-plugin-mock
  template:
    metadata:
      labels:
        name: nvidia-device-plugin-mock
    spec:
      nodeSelector:
        gpu-pool: h100
      tolerations:
        - operator: Exists
      containers:
        - name: nvidia-device-plugin
          image: nvcr.io/nvidia/k8s-device-plugin:v0.18.2
          # The plugin resolves MIG capabilities through
          # /proc/driver/nvidia-caps/mig-minors, hardcoded and absolute, and it
          # does so while building its device map — so a plugin that cannot read
          # it advertises nothing at all rather than degrading.
          #
          # That path cannot be delivered the usual two ways. runc refuses any
          # mount whose target is inside /proc ("cannot be mounted because it is
          # inside /proc"), so the pod spec cannot place it; and an LD_PRELOAD
          # rewriter like libmockfs.so cannot reach it either, because the plugin
          # is a Go binary and Go's os package issues its own syscalls instead of
          # calling libc. What is left is for the container to mount it over
          # itself, which the kernel does allow from a privileged container.
          #
          # $0 is the "--" below, so "$@" is exactly the args list.
          command:
            - /bin/sh
            - -c
            - |
              set -eu
              staged=/var/lib/nvml-mock/driver/proc/driver
              # The node-agent stages the capability surface asynchronously, and
              # this DaemonSet is often admitted first. Waiting here rather than
              # in an initContainer is not a style choice: the mount has to
              # happen in this container's mount namespace.
              waited=0
              while [ ! -f "$staged/nvidia-caps/mig-minors" ]; do
                if [ "$waited" -ge 180 ]; then
                  echo "no MIG capability table staged at $staged after ${waited}s;" \
                       "is the chart installed with gpu.mig.enabled=true?" >&2
                  exit 1
                fi
                waited=$((waited + 1))
                sleep 1
              done
              # busybox mount, so -o bind rather than --bind.
              mount -o bind "$staged" /proc/driver
              exec nvidia-device-plugin "$@"
            - --
          args:
            - "--nvidia-driver-root=/var/lib/nvml-mock/driver"
            - "--driver-root-ctr-path=/var/lib/nvml-mock/driver"
            - "--device-discovery-strategy=nvml"
            # The scenario's subject. Every MIG device is published as
            # nvidia.com/gpu, which is why the profiles declare a uniform
            # partitioning — `single` rejects a node whose partitions differ.
            - "--mig-strategy=single"
            # MEP-0002: deliver the allocated partition's device nodes into the
            # container. For a MIG device that is the parent /dev/nvidiaN plus
            # the two cap nodes guarding its GPU and compute instance, all
            # rooted at --nvidia-driver-root, which is where the node-agent
            # staged them.
            - "--pass-device-specs=true"
          securityContext:
            # Required for the self-mount above, and already how the non-MIG
            # manifest runs.
            privileged: true
          volumeMounts:
            - name: mock-root
              mountPath: /var/lib/nvml-mock
              readOnly: true
            - name: device-plugins
              mountPath: /var/lib/kubelet/device-plugins
      volumes:
        - name: mock-root
          hostPath:
            path: /var/lib/nvml-mock
        - name: device-plugins
          hostPath:
            path: /var/lib/kubelet/device-plugins
```

### Helmfile draft

```yaml
environments:
  hgx: {values: [scenarios/hgx.yaml]}
  rack: {values: [scenarios/rack.yaml]}
  sharing: {values: [scenarios/sharing.yaml]}
---
kubeContext: kind-{{ .Environment.Name }}
helmDefaults: {wait: true, timeout: 600}
repositories:
  - {name: nvidia, url: https://helm.ngc.nvidia.com/nvidia}
  - {name: vm, url: https://victoriametrics.github.io/helm-charts}
releases:
  - name: cilium
    namespace: kube-system
    chart: oci://quay.io/cilium/charts/cilium
    version: 1.20.6
    values: [values/cilium.yaml, {k8sServiceHost: {{ .Environment.Name }}-control-plane}]
  - name: nvml-mock
    namespace: mokka
    chart: oci://ghcr.io/nvidia/k8s-test-infra/chart/nvml-mock
    version: 0.10.0
    needs: [kube-system/cilium]
    values:
      - values/mokka.yaml
      - gpu: {profile: {{ .Values.profile }}}
{{- if .Values.modules.gpuPlugin }}
      - values/mokka-sharing.yaml
{{- end }}
  - name: vm
    namespace: monitoring
    chart: vm/victoria-metrics-k8s-stack
    version: 0.102.0
    installed: {{ .Values.modules.monitoring }}
    needs: [kube-system/cilium]
    values: [values/victoria.yaml]
  - name: gpu-operator
    namespace: gpu-operator
    chart: nvidia/gpu-operator
    version: v26.7.3
    installed: {{ .Values.modules.gpuDra }}
    wait: false
    needs: [mokka/nvml-mock]
    values:
      - values/gpu-dra.yaml
{{- if .Values.modules.computeDomain }}
      - values/compute-domain.yaml
{{- end }}
  - name: nvsentinel
    namespace: nvsentinel
    chart: oci://ghcr.io/nvidia/nvsentinel
    version: v1.38.0
    installed: {{ .Values.modules.health }}
    needs: [gpu-operator/gpu-operator]
    values: [values/nvsentinel.yaml]
  - name: dranet
    namespace: dranet
    chart: oci://registry.k8s.io/networking/charts/dranet
    version: v1.5.0
    installed: {{ .Values.modules.nic }}
    needs: [mokka/nvml-mock]
    values: [values/dranet.yaml]
```

### Scenario file, hgx

```yaml
profile: h100
modules: {gpuDra: true, gpuPlugin: false, monitoring: true, health: true, nic: false, computeDomain: false}
```

### Holmes access

```yaml
apiVersion: v1
kind: Namespace
metadata: {name: sre-agent}
---
apiVersion: v1
kind: ServiceAccount
metadata: {name: holmes, namespace: sre-agent}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: holmes-cluster-read}
rules:
  - {apiGroups: [""], resources: [nodes, namespaces, persistentvolumes], verbs: [get, list]}
  - {apiGroups: [resource.k8s.io], resources: [resourceslices, deviceclasses], verbs: [get, list]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: holmes-cluster-read}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: holmes-cluster-read}
subjects: [{kind: ServiceAccount, name: holmes, namespace: sre-agent}]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: holmes-namespace-read}
rules:
  - {apiGroups: [""], resources: [pods, pods/log, events, services, persistentvolumeclaims], verbs: [get, list]}
  - {apiGroups: [apps], resources: [deployments, replicasets, daemonsets, statefulsets], verbs: [get, list]}
  - {apiGroups: [batch], resources: [jobs, cronjobs], verbs: [get, list]}
  - {apiGroups: [events.k8s.io], resources: [events], verbs: [get, list]}
  - {apiGroups: [networking.k8s.io], resources: [networkpolicies], verbs: [get, list]}
  - {apiGroups: [resource.k8s.io], resources: [resourceclaims, resourceclaimtemplates], verbs: [get, list]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: holmes-read, namespace: default}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: holmes-namespace-read}
subjects: [{kind: ServiceAccount, name: holmes, namespace: sre-agent}]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: holmes-read, namespace: nvsentinel}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: holmes-namespace-read}
subjects: [{kind: ServiceAccount, name: holmes, namespace: sre-agent}]
```

### Holmes (gateway values are placeholders)

```yaml
createServiceAccount: false
customServiceAccountName: holmes
nodeSelector: {node-role.kubernetes.io/control-plane: ""}
tolerations: [{key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule}]
resources: {requests: {cpu: 100m, memory: 512Mi}, limits: {memory: 1536Mi}}
additionalEnvVars:
  - {name: OPENAI_API_BASE, value: "http://gateway.invalid/v1"}
  - {name: OPENAI_API_KEY, value: "placeholder"}
modelList:
  agent: {api_key: "{{ env.OPENAI_API_KEY }}", api_base: "{{ env.OPENAI_API_BASE }}", model: openai/placeholder}
toolsets:
  kubernetes/core: {enabled: true}
  kubernetes/logs: {enabled: true}
  robusta: {enabled: false}
  internet: {enabled: false}
  connectivity_check: {enabled: false}
  bash: {enabled: false}
  skills: {enabled: true}
  prometheus/metrics: {enabled: true, subtype: victoriametrics, config: {prometheus_url: "http://vmsingle-vm.monitoring.svc.cluster.local:8428"}}
  victorialogs: {enabled: true, config: {api_url: "http://vlsingle-vm.monitoring.svc.cluster.local:9428"}}
```
