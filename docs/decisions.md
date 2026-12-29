# Decisions

Newest first inside each table. Evidence for every item is in [spikes.md](spikes.md).

## Changed after the spikes (approved 2026-12-28)

| # | Decision | Reason | Rejected |
|---|---|---|---|
| 1 | Docker Desktop is the supported engine | It is what this Mac runs, and all spikes passed on it | OrbStack: not installed and not tested |
| 2 | The lab is built from modules. A scenario is a list of modules, and a single run can switch one off | Each test should start only what it needs | Three fixed stacks: more duplicated files and memory |
| 3 | No cert-manager, as long as only the NVSentinel parts in `values/nvsentinel.yaml` are on | NVSentinel's README lists it as required, but only some parts use it: janitor (reboot and GPU reset), janitor-provider, preflight, lifecycle-manager, the TLS platform-connector deployment, and the MongoDB and PostgreSQL stores. We use none of them. Our rendered chart has 0 certificate objects and 0 webhooks | Installing it now: nothing would use it. **Add it before turning on any of those parts** |
| 4 | The GPU Operator installs the DRA driver (`GPUCluster` mode) | One install covers `hgx` and `rack`. NVSentinel supports it directly | Separate DRA chart: a second owner for the same components |
| 5 | We own a DeviceClass that maps `nvidia.com/gpu` to DRA | The operator's class does not set `extendedResourceName`, and without it pods stay Pending | Editing the operator's class: the operator would revert it |
| 6 | Circuit breaker: `percentage: 0`, keeping the limit of two nodes quarantined at the same time. It trips on the next event after that, for example a third faulty node or one of the two recovering | The default trips on two separate faults within 5 minutes, so experiments would break each other | Turning the breaker off: experiment 6 tests it |
| 7 | DCGM connection debounce: 8 failures | One DCGM restart cordoned two healthy nodes | Default of 1 |
| 8 | A lost GPU is found by a GPU-count alert and by Xid 79 in the kernel log | Its metrics disappear and NVSentinel does not notice | DRA driver health check: it marked all 8 GPUs bad and did not recover |
| 9 | NVLink errors raise an alert only | NVSentinel does not act on them. The exporter can expose the counters | Custom cordon rule: more than the brief asks |
| 10 | `sharing` uses the device plugin, never on a node that uses DRA | MIG and allocation-aware memory do not work through DRA on Mokka | Dropping the scenario |
| 11 | `aicr validate` is not used | It mostly checks for AICR's own install | - |
| 12 | HolmesGPT is removed for now (milestone 7) | User's decision. It may return later | A local model on this 16 GB Mac: only about 3 GB would be left for it |

| 13 | A local image cache (zot v2.1.24, one container beside the cluster) | One image crawled at 6 KB/s on one node and blocked the rest. Each build fetched about 9 GB. With the cache: 3.7 GB once, then builds take 205 s instead of 343 s | Retrying slow downloads: still depends on the network. `kind load`: copies every image to every node by hand |
| 14 | `up` waits for the exact number of ready workers | `kubectl rollout status` accepts a DaemonSet that has no pods yet, so `up` once returned with no GPUs | Fixed sleeps |

| 15 | Network rules limit incoming traffic only, for monitoring, GPU Operator and NVSentinel | Each allowed flow was seen being blocked first, so nothing is guessed. Blocking NVSentinel from DCGM makes it cordon healthy nodes, so that flow must stay open | Limiting outgoing traffic too: many more rules, little gain in a lab |
| 16 | `GpuMissing` compares a node with its own highest GPU count of the last day | GPU models have different counts (h100 has 8, gb300 has 4), and one hour was too short for a critical alert | A fixed 8 |
| 17 | IMEX daemons may talk to each other (`allow-imex-peers` in `manifests/netpol-gpu-operator.yaml`), and `check rack` asks the daemons whether they are connected | Without the rule each daemon reached only itself, 1 of 2, while the `ComputeDomain` still said Ready | Trusting the Ready status. Leaving the network policy out on `rack` |
| 18 | `mig` is a module of its own | MIG and allocation-aware memory cannot run together on Mokka, so `sharing` has two variants | A fourth scenario |

## Kept from the brief

| Decision | Status |
|---|---|
| kind, one control plane plus workers | `hgx` and `rack` use three workers, `sharing` uses one |
| Cilium with kube-proxy replacement | Tested on Kubernetes 1.37.0 |
| One helmfile that we own, run by `mise`. No Flux, no hosted CI | Tested on all three scenarios |
| Mokka, latest release, pinned | 0.10.0 |
| NVSentinel detects, cordons, drains and recovers | Tested |
| VictoriaMetrics, VictoriaLogs, Grafana. No Prometheus server, no Loki | One chart covers all of it |
| The stack fits in 10 GiB | Kept, although more memory was offered. It fits |
| vGPU, Confidential Computing, InfiniBand fabric tools: no | None is needed by an experiment |

## Smaller choices

| Decision | Reason |
|---|---|
| Kubernetes 1.37.0 | No kind image for 1.38 was found. 1.38 is the next upgrade |
| The network check allows 10 s for all pods to answer, but no failed request | Measured: in 16 of 40 tries a Ready pod got its first traffic up to 1.2 s late. No request failed |
| Faults are injected only with `nvml-mock-ctl`, never through Helm | Changing Mokka through Helm restarts the GPU stack |
| One worker reads the kernel log | All kind nodes share one kernel, so others would see the same Xid |
| Neutral node label `gpu-pool`, and kubelet `nodeStatusMaxImages: 0` | Cheap now, and needed if an agent is ever tested here |
| The experiment runner is one small typed Python program, run by `uv` | It needs timeouts, YAML and JSON. Bash would be harder to test |
| No Alertmanager | Tests read alert state from VictoriaMetrics. Nobody is paged by a lab |
