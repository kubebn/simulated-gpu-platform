# Decisions

Newest first inside each table. Evidence for every item is in [spikes.md](spikes.md).

## Changed after the spikes (approved 2026-12-28)

| # | Decision | Reason | Rejected |
|---|---|---|---|
| 1 | Docker Desktop is the supported engine | It is what this Mac runs, and all spikes passed on it | OrbStack: not installed and not tested |
| 2 | The lab is built from modules. A scenario is a list of modules, and a single run can switch one off | Each test should start only what it needs | Three fixed stacks: more duplicated files and memory |
| 3 | No cert-manager | Nothing installed uses it. NVSentinel in kubernetes mode renders no certificate resources | Keeping it "in case": one more thing to pin and wait for |
| 4 | The GPU Operator installs the DRA driver (`GPUCluster` mode) | One install covers `hgx` and `rack`. NVSentinel supports it directly | Separate DRA chart: a second owner for the same components |
| 5 | We own a DeviceClass that maps `nvidia.com/gpu` to DRA | The operator's class does not set `extendedResourceName`, and without it pods stay Pending | Editing the operator's class: the operator would revert it |
| 6 | Circuit breaker: `percentage: 0`, keeping the limit on nodes quarantined at the same time | The default trips on two separate faults within 5 minutes, so experiments would break each other | Turning the breaker off: experiment 6 tests it |
| 7 | DCGM connection debounce: 8 failures | One DCGM restart cordoned two healthy nodes | Default of 1 |
| 8 | A lost GPU is found by a GPU-count alert and by Xid 79 in the kernel log | Its metrics disappear and NVSentinel does not notice | DRA driver health check: it marked all 8 GPUs bad and did not recover |
| 9 | NVLink errors raise an alert only | NVSentinel does not act on them. The exporter can expose the counters | Custom cordon rule: more than the brief asks |
| 10 | `sharing` uses the device plugin, never on a node that uses DRA | MIG and allocation-aware memory do not work through DRA on Mokka | Dropping the scenario |
| 11 | `aicr validate` is not used | It mostly checks for AICR's own install | - |
| 12 | Holmes is on hold (milestone 7) | User's decision. No model source has been chosen | A local model on this 16 GB Mac: only about 3 GB would be left for it |

## Kept from the brief

| Decision | Status |
|---|---|
| kind, one control plane plus workers | `hgx` and `rack` use three workers, `sharing` uses one |
| Cilium with kube-proxy replacement | Tested on Kubernetes 1.37.0 |
| One helmfile that we own, run by `mise`. No Flux, no hosted CI | Tested on `sharing`. Rendered for `hgx` and `rack` |
| Mokka, latest release, pinned | 0.10.0 |
| NVSentinel acts, Holmes explains and never changes the cluster | Access limits tested |
| VictoriaMetrics, VictoriaLogs, Grafana. No Prometheus server, no Loki | One chart covers all of it |
| The stack fits in 10 GiB | Kept, although more memory was offered. It fits |
| vGPU, Confidential Computing, InfiniBand fabric tools: no | None is needed by an experiment |

## Smaller choices

| Decision | Reason |
|---|---|
| Kubernetes 1.37.0 | No kind image for 1.38 was found. 1.38 is the next upgrade |
| Faults are injected only with `nvml-mock-ctl`, never through Helm | Changing Mokka through Helm restarts the GPU stack |
| One worker reads the kernel log | All kind nodes share one kernel, so others would see the same Xid |
| Neutral node label `gpu-pool`, and kubelet `nodeStatusMaxImages: 0` | Holmes must not see that the GPUs are simulated |
| The experiment runner is one small typed Python program, run by `uv` | It needs timeouts, YAML and JSON scoring. Bash would be harder to test |
| Scores come from code, not from a second model | Required by the brief, and repeatable |
| No Alertmanager | Tests read alert state from VictoriaMetrics. Nobody is paged by a lab |
