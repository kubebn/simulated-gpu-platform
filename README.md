# Simulated GPU platform

A Kubernetes GPU platform that runs on a laptop **without any GPU**. It builds with one command. A second command breaks a GPU on purpose and proves that the platform notices, moves the work away and recovers.

**All GPUs, network cards and faults are simulated** with [NVIDIA Mokka](https://github.com/NVIDIA/k8s-test-infra). The software around them is real: Kubernetes, the NVIDIA GPU Operator, DCGM, the NVIDIA DRA driver, NVSentinel and VictoriaMetrics. See [What this does not prove](#what-this-does-not-prove).

## Try it

You need Docker Desktop with about 12 GB of memory, 20 GB of free disk, and [mise](https://mise.jdx.dev) 2026.12.2 or newer. mise installs every other tool in the right version. Tested on Apple Silicon with 16 GB.

```bash
mise trust && mise install
mise run setup          # secret scan before every commit
mise run up hgx         # about 5 minutes, longer the first time
mise run exp 01         # overheat a GPU and watch the platform react
mise run down hgx
```

`exp 01` prints what happens and when:

```
target     hgx-worker3 gpu 0
detected   41.9s      the fault is seen
cordoned   41.9s      the node takes no new work
moved      43.0s      the workload runs on another node
recovered  17.5s      after cooling, the node is back
PASS
```

| Command | What it does |
|---|---|
| `mise run up hgx --without monitoring` | Builds without a module, to save time and memory |
| `mise run check <name>` | Tests one part: `core`, `mokka`, `gpu`, `monitoring`, `alerts`, `dashboards`, `health`, `netpol`, `quiet`, `dcgm-restart`. On the smaller labs: `rack`, `sharing` |
| `mise run exp 01 02 03` | Runs experiments one after another |
| `mise run ci` | Everything from a clean start, about an hour |
| `mise run clean-cache` | Deletes the local image cache (about 5 GB) |

To open the dashboards, run this and go to http://localhost:3000 (user `admin`):

```bash
export KUBECONFIG=.kube/hgx.config
kubectl -n monitoring get secret vm-grafana -o jsonpath='{.data.admin-password}' | base64 -d; echo
kubectl -n monitoring port-forward svc/vm-grafana 3000:80
```

## Two smaller labs

The main lab is `hgx`. Two others test one topic each and start in one to two minutes once the image cache is filled. Run one lab at a time.

```bash
mise run up rack && mise run check rack
mise run down rack
mise run up sharing && mise run check sharing      # add --without mig to `up` for whole GPUs
mise run down sharing
```

| Lab | What it is | What the check showed |
|---|---|---|
| `rack` | 3 workers with 4 simulated GB300 GPUs each, simulated network cards, NVLink domains | One claim gets a GPU and a network card on the same NUMA node. A two-node `ComputeDomain` becomes Ready, its two IMEX daemons really connect, and it recovers after one daemon is deleted |
| `sharing` | 1 worker with 2 simulated H100 GPUs, shared through the NVIDIA device plugin | 14 pods get 14 different MIG slices and the 15th waits. With whole GPUs, used memory follows the pods |

Two findings worth knowing:

- **A `ComputeDomain` can say Ready while its nodes cannot reach each other.** A network policy blocked them and the status did not change. The check asks the IMEX daemons themselves.
- **With this device plugin, one lost GPU takes the whole node out**, and it stays out until the plugin restarts, even after the GPU is back. Xid 48 changes nothing.

`mise run ci` and `check netpol` cover `hgx` only.

## What is inside

This is the `hgx` lab.


| Part | Software | Job |
|---|---|---|
| Cluster | kind, Kubernetes 1.37, Cilium | One control plane, three GPU workers, no kube-proxy |
| GPUs | Mokka | 24 simulated H100 GPUs |
| GPU allocation | NVIDIA GPU Operator and DRA driver | A pod asks for `nvidia.com/gpu: 1`. There is no device plugin |
| Health | DCGM and NVSentinel | Finds a faulty GPU, takes the node out of service, moves the work, brings the node back |
| Monitoring | VictoriaMetrics, VictoriaLogs, Grafana | 12 alerts, each with a [runbook](runbooks/README.md), and two dashboards |

## Results

From one `mise run ci` on 2026-12-29, on a Mac mini (M2 Pro, 16 GB). All 9 checks and all 11 experiments passed.

| # | What breaks | What the platform does | Node out of service after | Back after repair |
|---|---|---|---|---|
| 00 | Nothing | Stays quiet for 15 minutes | - | - |
| 01 | A GPU overheats | Moves the work, brings the node back | 42 s | 18 s |
| 02 | Memory errors that cannot be corrected | The same | 29 s | 34 s |
| 03 | A GPU disappears | The same | 6 s | 11 s |
| 04 | A GPU error (Xid) in the kernel log | The same, only on the affected node | 5 s | 21 s |
| 05 | NVLink errors | Alert only, the work stays | - | - |
| 06 | Three nodes fail together | Takes out two, then a safety stop protects the third | 45 s | 29 s |
| 07 | NVSentinel itself fails | The work keeps running, an alert fires | - | - |
| 08 | A wrong image name | No GPU is blamed | - | - |
| 09 | A GPU slows itself down | Alert only, the work stays | - | - |
| 11 | GPU memory cannot be repaired any more | Moves the work | 35 s | 25 s |

There is no 10: SRAM memory errors were tried, and nothing in this stack notices them.

| | |
|---|---|
| Run time | 63 minutes |
| Build | 5 min with a filled image cache |
| Peak memory | 7.3 GiB (limit 10 GiB) |
| Image cache on disk | 5.0 GB |

These times show how this software behaves on this laptop. They say nothing about real GPUs.

## What this does not prove

- **No GPU work happens.** Nothing here says anything about CUDA, NCCL, RDMA, training speed or real temperatures.
- **Faults are clean and simple.** Real hardware fails in messier ways and with other timing.
- **Nothing is really repaired.** The runner heals the simulated GPU. NVSentinel's automatic reboot and GPU reset are off.
- **Metrics follow time, not work.** Utilisation goes up and down on its own.
- **Only one worker reads the kernel log**, because all kind nodes share one kernel. So Xid faults are tested on that node only.

Two things to know before you copy this to real GPUs:

- NVIDIA says that GPU allocation through its DRA driver is **not yet officially supported**.
- The GPU Operator's `GPUCluster` mode, which this lab uses, is marked **experimental**.

NVSentinel needs cert-manager for its automatic repair features. This lab does not use them, see [decisions](docs/decisions.md).

## How it is organised

| Folder | Content |
|---|---|
| `scenarios/`, `clusters/` | Which modules run, and on which cluster |
| `helmfile.yaml.gotmpl`, `values/`, `manifests/` | What gets installed |
| `experiments/` | One small file per experiment |
| `runbooks/` | What to do when an alert fires |
| `dashboards/` | Grafana dashboards |
| `lab/` | The Python runner |
| `docs/` | [Plan](docs/plan.md), [decisions](docs/decisions.md), [test evidence](docs/spikes.md), [Mokka coverage](docs/mokka-coverage.md) |

## Licence

[Apache 2.0](LICENSE). `manifests/device-plugin.yaml` and `manifests/device-plugin-whole.yaml` are adapted from [NVIDIA Mokka](https://github.com/NVIDIA/k8s-test-infra), under the same licence.
