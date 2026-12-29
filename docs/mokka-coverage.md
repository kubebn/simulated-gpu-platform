# Mokka coverage

All 57 pages of the Mokka docs, for v0.10.0, the release this lab runs. On 2026-12-29 every page was read in full, plus the whole changelog. The one exception is the generated field tables in the middle of `crd-reference.md`.

**Use** is what this lab does with the page's feature. **Tested** means a spike here ran it (see [spikes.md](spikes.md)).

Everything Mokka reports is simulated. No row proves anything about CUDA, NCCL, RDMA traffic or performance.

## Features

| Feature | Page | Use | Scenario | Why, or why not | What it does not prove |
|---|---|---|---|---|---|
| Purpose and limits | `index.md` | Yes | all | Source for our "what is simulated" list | - |
| First install | `quickstart.md` | Yes | all | Install path, tested | - |
| Known gaps | `faq.md` | Yes | all | Lists surfaces that are not simulated | - |
| Architecture | `architecture.md` | Yes | all | Explains node agent, NRI and CDI | - |
| Profiles, metrics, fault fields | `configuration.md` | Yes | all | h100 and gb300 profiles tested | Metrics follow time, not workload |
| Chart install and behaviour | `helm-chart.md` | Yes | all | PCI selector and NRI tested | - |
| Chart values | `helm-chart-values.md` | Yes | all | Reference for our values file | - |
| Feature gates | `feature-gates.md` | Yes | rack | `NodeNetworkSurfaces` and `IMEXDownload` are on by default | - |
| Release policy | `support-policy.md` | Yes | all | Only the latest release gets fixes, so pin and upgrade often | - |
| Troubleshooting | `troubleshooting.md` | Yes | all | Input for our runbooks | - |
| Runtime faults | `nvml-mock-ctl.md` | Yes | hgx | The only way experiments inject faults. Heat, ECC, lost GPU, Xid and NVLink tested | Real failure timing or physics |
| Fault injection by Helm | `guides/failure-injection/README.md` | No | - | A Helm change restarts the GPU stack for about a minute | - |
| DRA driver | `guides/dra.md` | Yes | all | Tested through GPUCluster mode, not the guide's separate chart | A claim proves allocation, not GPU work |
| GPU and nearest NIC in one claim | `guides/dra.md` | Yes | rack | Tested with dranet v1.5.0 | Real locality or bandwidth |
| GPU Operator | `guides/gpu-operator.md` | Partly | all | We use GPUCluster mode, which this guide does not cover | Driver or toolkit installation |
| NVSentinel | `guides/nv-sentinel/README.md` | Partly | hgx | Values reused. We use kubernetes mode, so no MongoDB and no cert-manager | Real hardware recovery |
| ComputeDomain and IMEX | `guides/compute-domain/README.md` | Yes | rack | Tested: Ready in about 15 s with real IMEX daemons | NVLink memory sharing |
| Simulated NICs | `guides/nic-surfaces.md` | Yes | rack | 6 RDMA devices per node seen | RDMA traffic |
| Node Feature Discovery | `guides/nfd.md` | Yes | all | Comes with the GPU Operator | - |
| NRI injection | `guides/nri-injection.md` | Yes | all | Default path that gives pods the mock driver | - |
| NRI plugin | `components/nri-plugin.md` | Yes | all | PCI selector must match the GPUCluster plugin label | - |
| Node agent | `components/node-daemon.md` | Yes | all | Writes injected Xids to the kernel log. Tested | - |
| Fabric identity check | `tools/check-fabric.md` | Yes | rack | Tested, reports the clique per GPU | - |
| MIG | `guides/mig/README.md` | Yes | sharing | **Fails through DRA**, works with the device plugin. Tested: 14 slices, 14 pods | Running work on a slice |
| MIG reference | `mig.md` | Yes | sharing | As above | - |
| Device plugin | `guides/device-plugin.md` | Yes | sharing | Tested. Used only here, never beside DRA | - |
| Use in CI | `guides/ci-cd.md` | Yes | all | Same shape as `mise run ci` | - |
| vGPU guide | `guides/vgpu/README.md` | No | - | A hypervisor feature, not part of this lab | - |
| vGPU reference | `vgpu.md` | No | - | As above | - |
| GPU sharing with HAMi | `guides/hami.md` | No | - | Brings a second scheduler and device plugin | - |
| Slurm (Slinky) | `guides/slinky/README.md` | No | - | Workload platform, out of scope | - |
| Dynamo inference | `guides/dynamo/README.md` | No | - | Inference, out of scope | - |
| Run:ai fake GPU operator | `guides/runai-fgo/README.md` | No | - | For very large fake clusters. Not tested together upstream | - |
| Topograph | `guides/topograph/README.md` | No | - | The GPU Operator already sets `nvidia.com/gpu.clique` on the nodes (seen in the spike), which is enough here | - |
| GKE demo | `guides/mokka-gke-gpu-demo.md` | No | - | Cloud, 18 nodes | - |
| EKS install | `guides/install/aws/eks/README.md` | No | - | Cloud, costs money | - |
| DSX Air | `guides/dsx-air.md` | No | - | Hosted service | - |
| Guide index | `guides/README.md` | Yes | all | Navigation | - |
| Control plane | `control-plane.md` | No | - | Marked "in development, not ready for use" | - |
| Control plane binary | `tools/control-plane.md` | No | - | As above | - |
| CRD reference | `crd-reference.md` | No | - | Only for the control plane | - |
| KWOK data plane | `components/mokka-kwok.md` | No | - | As above | - |
| Kubelet helper | `components/mokka-kubelet-helper.md` | No | - | For simulated NUMA filesystems. DRA NUMA attributes are enough | - |
| Procfs hook | `components/mokka-procfs-hook.md` | Indirect | rack | Used by Mokka itself | - |
| Libraries and shims | `components/libraries-and-shims.md` | Indirect | all | Background | - |
| Node agent flags | `tools/node-agent.md` | Indirect | all | The chart sets them | - |
| NRI plugin flags | `tools/nri-plugin.md` | Indirect | all | The chart sets them | - |
| Tool index | `tools/README.md` | Indirect | all | Navigation | - |
| Capture a real node | `tools/mokka-capture.md` | Later | - | Useful once real GPU nodes exist | - |
| Capture guide | `contributing/capturing-a-real-node.md` | Later | - | As above | - |
| Stub generator | `tools/generate-bridge.md` | No | - | For Mokka developers | - |
| Contributing | `contributing/index.md` | No | - | For Mokka developers | - |
| Enhancement proposals | `contributing/enhancements.md` | No | - | For Mokka developers | - |
| Adding feature gates | `contributing/feature-gates.md` | No | - | For Mokka developers | - |
| Local development | `contributing/local-development.md` | No | - | Tilt setup we do not need | - |
| Pull requests | `contributing/pull-requests.md` | No | - | For Mokka developers | - |
| Testing | `contributing/testing.md` | No | - | For Mokka developers | - |
| Repository automation | `maintainers/repository-automation.md` | No | - | For Mokka maintainers | - |

## Features without a page of their own

| Feature | Where | Use | Why |
|---|---|---|---|
| Confidential Computing | `configuration.md` | No | A setting that can be read but protects nothing |
| InfiniBand fabric tools | `helm-chart.md` | No | `rack` already gets simulated RDMA devices from its NICs |
| Fabric health faults | `nvml-mock-ctl.md` | Maybe, `rack` | The docs name only `nvidia-smi -q` as a reader, so first find out whether anything in our stack reacts |
| Allocation-aware memory | `configuration.md` | Yes, `sharing` | Works with the device plugin and whole GPUs. Stays at 0 MiB with DRA or MIG |
| NUMA alignment | `guides/dra.md` | Yes, `hgx` | With 8 GPUs, DRA reports NUMA nodes 0 and 1. No separate scenario needed |
| Readings that change over time | `configuration.md` | Planned, `hgx` | `gpu.dynamicMetrics.enabled=true`. Tests that our alerts stay quiet with realistic noise. It also switches utilisation to bursts of 0-100 %. Not needed to pin a temperature: `nvml-mock-ctl temp` works without it |

## Found by the full reading

The rows marked **tested** ran on 2026-12-29.

| Feature | How | Where | What we learn |
|---|---|---|---|
| Throttling | `nvml-mock-ctl throttle --gpu N thermal` | Experiment 09, **tested** | Alert, no cordon. Only `sw_thermal` moves the counter, `thermal` does not |
| SRAM memory errors | `nvml-mock-ctl sram-ecc --gpu N ...` | **Not used** | Tested: nothing in our stack reacts. No condition, no metric, only `nvidia-smi` shows it |
| Row remapping failed | `set --gpu N remapped_rows.failure_occurred=true` | Experiment 11, **tested** | Cordon after 37 s |
| GPU memory full | `set --gpu N memory.used_bytes=... memory.free_bytes=...` | Alert `GpuMemoryFull`, **tested** | Warn before workloads fail |
| Allocated but idle | `util --gpu N 0` | Alert `GpuAllocatedIdle`, **tested** with a shorter wait | Wasted GPUs |
| More Xid codes | `fail ... --xid 63`, `74`, `94`, `95`, `119` | Runbook `GpuXidError`, **tested** | 74, 95 and 119 cordon the node. 63 and 94 do nothing |
| Xid seen only through NVML | `DCGM_FI_DEV_XID_ERROR` is already collected | Alert `GpuXidError`, **tested** | Also shows Xids that NVSentinel ignores |
| Reset with NVIDIA's tool | `nvidia-smi -r -i N` | Runbook `GpuMissing`, **tested** | Clears a heat fault. Writes no reset line, so an Xid fault stays open |
| GPU count of the profile | gb300 has 4 GPUs, h100 has 8 | `rack` | `GpuMissing` has no fixed 8, and the checks take the number from the scenario. The checks are **tested** on `rack`, the alert only on `hgx` |
| ComputeDomain after an IMEX daemon dies | Delete one daemon pod | `check rack`, **tested** | NotReady at once, Ready again after about 4 s. Without IMEX installed: not tested |
| Claim that can never be met | Constraint on `resource.kubernetes.io/pcieRoot` | `check rack`, **tested** | The pod stays Pending with "cannot allocate all claims" |
| MIG changed at run time | `nvidia-smi mig ...` | `check sharing`, **tested** | The slice is visible but not allocatable |
| Device plugin reacts to a fault | `fail --mode lost`, or Xid 48 and 79 | `check sharing`, **tested** (Xids once by hand) | A lost GPU, with or without Xid 79, makes all GPUs of the node unhealthy until the plugin restarts. Xid 48 does nothing |

## Limits to remember

- **A restart of a Mokka pod, or a Helm change, wipes every injected fault.** Nothing may restart Mokka during an experiment.
- A pod created while Mokka's NRI plugin is down starts without the simulated driver, and stays that way until it is recreated.
- After any change to Mokka, its consumers must restart too (GPU Operator DaemonSets, dranet).
- On `rack`, Mokka stages IMEX again after the install returns. Wait for it before creating pods.
- The allocation watcher overwrites `memory.used_bytes`, so it cannot be combined with `GpuMemoryFull` tests.

Also read: the full CHANGELOG, `tests/e2e/VERSION-MATRIX.md` and `skills/mokka/references/downstream-patterns.md`.
