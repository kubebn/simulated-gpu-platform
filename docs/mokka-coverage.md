# Mokka coverage

Every page in `NVIDIA/k8s-test-infra/docs`, read at commit `fa4c432` (2026-12-28), just after v0.10.0. 57 pages.

**Use** is what this lab does with the page's feature. **Tested** means a spike here ran it (see [spikes.md](spikes.md)).
**Read** is how the page was read: `full`, `part`, or `outline` (section headings and opening lines only).

Everything Mokka reports is simulated. No row proves anything about CUDA, NCCL, RDMA traffic or performance.

## Features

| Feature | Page | Read | Use | Scenario | Why, or why not | What it does not prove |
|---|---|---|---|---|---|---|
| Purpose and limits | `index.md` | full | Yes | all | Source for our "what is simulated" list | - |
| First install | `quickstart.md` | full | Yes | all | Install path, tested | - |
| Known gaps | `faq.md` | full | Yes | all | Lists surfaces that are not simulated | - |
| Architecture | `architecture.md` | outline | Yes | all | Explains node agent, NRI and CDI | - |
| Profiles, metrics, fault fields | `configuration.md` | part | Yes | all | h100 and gb300 profiles tested | Metrics follow time, not workload |
| Chart install and behaviour | `helm-chart.md` | outline | Yes | all | PCI selector and NRI tested | - |
| Chart values | `helm-chart-values.md` | part | Yes | all | Reference for our values file | - |
| Feature gates | `feature-gates.md` | full | Yes | rack | `NodeNetworkSurfaces` and `IMEXDownload` are on by default | - |
| Release policy | `support-policy.md` | full | Yes | all | Only the latest release gets fixes, so pin and upgrade often | - |
| Troubleshooting | `troubleshooting.md` | part | Yes | all | Input for our runbooks | - |
| Runtime faults | `nvml-mock-ctl.md` | part | Yes | hgx | The only way experiments inject faults. Heat, ECC, lost GPU, Xid and NVLink tested | Real failure timing or physics |
| Fault injection by Helm | `guides/failure-injection/README.md` | part | No | - | A Helm change restarts the GPU stack for about a minute | - |
| DRA driver | `guides/dra.md` | full | Yes | all | Tested through GPUCluster mode, not the guide's separate chart | A claim proves allocation, not GPU work |
| GPU and nearest NIC in one claim | `guides/dra.md` | full | Yes | rack | Tested with dranet v1.5.0 | Real locality or bandwidth |
| GPU Operator | `guides/gpu-operator.md` | full | Partly | all | We use GPUCluster mode, which this guide does not cover | Driver or toolkit installation |
| NVSentinel | `guides/nv-sentinel/README.md` | full | Partly | hgx | Values reused. We use kubernetes mode, so no MongoDB and no cert-manager | Real hardware recovery |
| ComputeDomain and IMEX | `guides/compute-domain/README.md` | full | Yes | rack | Tested: Ready in about 15 s with real IMEX daemons | NVLink memory sharing |
| Simulated NICs | `guides/nic-surfaces.md` | part | Yes | rack | 6 RDMA devices per node seen | RDMA traffic |
| Node Feature Discovery | `guides/nfd.md` | outline | Yes | all | Comes with the GPU Operator | - |
| NRI injection | `guides/nri-injection.md` | full | Yes | all | Default path that gives pods the mock driver | - |
| NRI plugin | `components/nri-plugin.md` | outline | Yes | all | PCI selector must match the GPUCluster plugin label | - |
| Node agent | `components/node-daemon.md` | outline | Yes | all | Writes injected Xids to the kernel log. Tested | - |
| Fabric identity check | `tools/check-fabric.md` | outline | Yes | rack | Tested, reports the clique per GPU | - |
| MIG | `guides/mig/README.md` | full | Yes | sharing | **Fails through DRA**, works with the device plugin. Tested: 14 slices, 14 pods | Running work on a slice |
| MIG reference | `mig.md` | outline | Yes | sharing | As above | - |
| Device plugin | `guides/device-plugin.md` | outline | Yes | sharing | Tested. Used only here, never beside DRA | - |
| Use in CI | `guides/ci-cd.md` | full | Yes | all | Same shape as `mise run ci` | - |
| vGPU guide | `guides/vgpu/README.md` | outline | No | - | A hypervisor feature, not part of this lab | - |
| vGPU reference | `vgpu.md` | outline | No | - | As above | - |
| GPU sharing with HAMi | `guides/hami.md` | outline | No | - | Brings a second scheduler and device plugin | - |
| Slurm (Slinky) | `guides/slinky/README.md` | outline | No | - | Workload platform, out of scope | - |
| Dynamo inference | `guides/dynamo/README.md` | outline | No | - | Inference, out of scope | - |
| Run:ai fake GPU operator | `guides/runai-fgo/README.md` | outline | No | - | For very large fake clusters. Not tested together upstream | - |
| Topograph | `guides/topograph/README.md` | outline | No | - | Needs four workers. DRA already sets the clique label | - |
| GKE demo | `guides/mokka-gke-gpu-demo.md` | outline | No | - | Cloud, 18 nodes | - |
| EKS install | `guides/install/aws/eks/README.md` | outline | No | - | Cloud, costs money | - |
| DSX Air | `guides/dsx-air.md` | outline | No | - | Hosted service | - |
| Guide index | `guides/README.md` | full | Yes | all | Navigation | - |
| Control plane | `control-plane.md` | outline | No | - | Marked "in development, not ready for use" | - |
| Control plane binary | `tools/control-plane.md` | outline | No | - | As above | - |
| CRD reference | `crd-reference.md` | outline | No | - | Only for the control plane | - |
| KWOK data plane | `components/mokka-kwok.md` | outline | No | - | As above | - |
| Kubelet helper | `components/mokka-kubelet-helper.md` | outline | No | - | For simulated NUMA filesystems. DRA NUMA attributes are enough | - |
| Procfs hook | `components/mokka-procfs-hook.md` | outline | Indirect | rack | Used by Mokka itself | - |
| Libraries and shims | `components/libraries-and-shims.md` | outline | Indirect | all | Background | - |
| Node agent flags | `tools/node-agent.md` | outline | Indirect | all | The chart sets them | - |
| NRI plugin flags | `tools/nri-plugin.md` | outline | Indirect | all | The chart sets them | - |
| Tool index | `tools/README.md` | outline | Indirect | all | Navigation | - |
| Capture a real node | `tools/mokka-capture.md` | outline | Later | - | Useful once real GPU nodes exist | - |
| Capture guide | `contributing/capturing-a-real-node.md` | outline | Later | - | As above | - |
| Stub generator | `tools/generate-bridge.md` | outline | No | - | For Mokka developers | - |
| Contributing | `contributing/index.md` | outline | No | - | For Mokka developers | - |
| Enhancement proposals | `contributing/enhancements.md` | outline | No | - | For Mokka developers | - |
| Adding feature gates | `contributing/feature-gates.md` | outline | No | - | For Mokka developers | - |
| Local development | `contributing/local-development.md` | outline | No | - | Tilt setup we do not need | - |
| Pull requests | `contributing/pull-requests.md` | outline | No | - | For Mokka developers | - |
| Testing | `contributing/testing.md` | outline | No | - | For Mokka developers | - |
| Repository automation | `maintainers/repository-automation.md` | outline | No | - | For Mokka maintainers | - |

## Features without a page of their own

| Feature | Where | Use | Why |
|---|---|---|---|
| Confidential Computing | `configuration.md` | No | A setting that can be read but protects nothing |
| InfiniBand fabric tools | `helm-chart.md` | No | `rack` already gets simulated RDMA devices from its NICs |
| Fabric health faults | `nvml-mock-ctl.md` | Maybe, `rack` | Not tested |
| Allocation-aware memory | `configuration.md` | Yes, `sharing` | Works with the device plugin and whole GPUs. Stays at 0 MiB with DRA or MIG |
| NUMA alignment | `guides/dra.md` | Yes, `hgx` | With 8 GPUs, DRA reports NUMA nodes 0 and 1. No separate scenario needed |
| Changing temperature and power | `configuration.md` | Yes, `hgx` | Needs `gpu.dynamicMetrics.enabled=true`. Not tested |

Also read: CHANGELOG breaking changes from 0.4.1 to 0.10.0, `tests/e2e/VERSION-MATRIX.md` and `skills/mokka/references/downstream-patterns.md`.
