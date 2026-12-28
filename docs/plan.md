# Plan: simulated GPU undercloud

Status: **approved on 2026-12-28, in progress.** Milestone 7 (Holmes) is on hold.
Evidence: [spikes.md](spikes.md). Reasons: [decisions.md](decisions.md). Mokka features: [mokka-coverage.md](mokka-coverage.md).

## 1. What we build

`mise run up hgx` builds a Kubernetes GPU platform on a laptop with no GPUs.
`mise run exp 01` breaks one simulated GPU, checks that the platform notices and reacts, and records how long it took.
Later, `mise run ci:agent` asks an SRE agent what happened and scores the answer.

Every GPU, NIC and fault is simulated. The lab proves control-plane behaviour only: never performance, CUDA, NCCL or RDMA.

## 2. Modules and scenarios

A scenario is a small file that lists modules. A test starts only what it needs.

| Module | Installs | `hgx` | `rack` | `sharing` |
|---|---|---|---|---|
| core (always on) | kind, Cilium, Mokka | yes | yes | yes |
| `gpuDra` | GPU Operator in `GPUCluster` mode, our DeviceClass | yes | yes | - |
| `gpuPlugin` | NVIDIA device plugin | - | - | yes |
| `monitoring` | VictoriaMetrics, VictoriaLogs, vlagent, vmalert, Grafana | yes | optional | - |
| `health` | NVSentinel | yes | optional | - |
| `nic` | dranet | - | yes | - |
| `computeDomain` | IMEX support in the DRA driver | - | yes | - |
| `agent` (on hold) | HolmesGPT | optional | - | - |

Rules, enforced by the runner before anything is installed:

- `gpuDra` and `gpuPlugin` are never both on.
- `health` needs `gpuDra`. `agent` needs `monitoring`.
- An experiment lists the modules it needs, and refuses to run if one is off.
- One scenario runs at a time.

| Scenario | GPU profile | Workers | Memory |
|---|---|---|---|
| `hgx` | h100 | 3 | 7.2 GiB peak, measured |
| `hgx` with `agent` | h100 | 3 | about 9.2 GiB, calculated |
| `rack` | gb300 | 3 | 3.8 GiB measured without optional modules |
| `sharing` | h100 | 1 | 1.9 GiB, measured |

The limit stays at 10 GiB. If `hgx` with `agent` goes over it, lower Holmes's limit first, then ask.

## 3. Repository

| Path | Why it exists |
|---|---|
| `mise.toml` | Pins every tool, and is the only entry point |
| `helmfile.yaml.gotmpl` | The one install file |
| `scenarios/` | One module list per scenario |
| `clusters/` | One kind file per scenario, plus the journald file |
| `values/` | One Helm values file per release |
| `manifests/` | Our own Kubernetes objects: DeviceClass, scrapes, alerts, RBAC, policies |
| `dashboards/` | Grafana dashboards |
| `experiments/` | One file per experiment |
| `runbooks/` | One folder per alert, written as a Holmes skill so people and the agent share it |
| `lab/` | The runner: a small typed Python package |
| `tests/` | Scoring tests with recorded answers |
| `docs/` | These documents |

`results/` and `.env` are git-ignored.

### Versions

| Component | Version |
|---|---|
| kind, kubectl, Helm, helmfile | 0.33.0, 1.37.4, 4.3.2, 1.9.0 |
| yq, jq, gitleaks | 4.55.1, 1.8.2, 8.30.1 |
| uv, Python, ruff, mypy, PyYAML | 0.14.0, 3.13.18, 0.17.8, 2.5.0, 6.0.5 (not yet used in a spike) |
| Cilium, Mokka, GPU Operator | 1.20.6, 0.10.0, v26.7.3 |
| Victoria stack, NVSentinel, dranet, Holmes | 0.102.0, v1.38.0, v1.5.0, 0.50.0 |

| Image we choose | Digest |
|---|---|
| `kindest/node:v1.37.0` | `sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5` |
| `debian:bookworm-slim` | `sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c` |
| `registry.k8s.io/pause:3.10` | `sha256:ee6521f290b2168b6e0935a181d4cff9be1ac3f505666ef0e3c98fae8199917a` |
| `registry.k8s.io/e2e-test-images/agnhost:2.53` | `sha256:99c6b4bb4a1e1df3f0b3752168c89358794d02258ebebc26bf21c29399011a85` |
| `nvcr.io/nvidia/k8s-device-plugin:v0.18.2` | `sha256:b5788e29e7ae5272de8de863ebe386d6611e608421a6ecc5b4e7d5952aba637f` |

## 4. Rules for every implementing agent

Give each agent this section, the version tables, its task, and the parts of `spikes.md` the task names.

- Change only the files in the task. One short session, at most five files.
- Copy working values from `spikes.md`. Do not invent new ones.
- Pass `--context kind-<scenario>` and the lab's own kubeconfig on every `kubectl` and `helm` call.
- **Stop and ask** if a version does not work, a test would need weakening, you need another tool or file, or memory goes over 10 GiB.
- Never disable a check to make it pass. Never commit a secret.
- Python is fully typed, raises specific errors, and has no default parameter values.
- The architect reviews every change to RBAC, network policies and secrets.

Default "out of scope" for every task: other milestones, new tools, refactoring.

## 5. Experiments

Each experiment is one file:

```yaml
id: "01"
name: gpu-overheats
scenario: hgx
needs: [gpuDra, monitoring, health]
target: workload-gpu            # the GPU given to the test workload
inject: [{ctl: "temp 142"}]
expect:
  condition: GpuThermalMarginWatch
  cordoned: target              # target, none, or a number of nodes
  workload_moves: true
  alerts: [GpuNodeQuarantined]
recover: [{ctl: "reset"}]
timeouts: {detect: 120, drain: 60, recover: 90}
truth: {cause: gpu_thermal, blames_gpu: true}   # hidden from the agent
```

| # | Experiment | Injection | Expected | Recovery | Spike |
|---|---|---|---|---|---|
| 0 | Nothing is wrong | None, 15 minutes | No alert, no cordon | - | Passed |
| 1 | GPU overheats | `temp 142` | Cordon, drain, workload moves | `reset` | Passed |
| 2 | Uncorrectable ECC | `fail --mode ecc_uncorrectable` | Alert, cordon, drain | `fail --mode healthy` | Passed without the alert |
| 3 | GPU lost | `fail --mode fallen_off_bus --xid 79` on the node that reads the kernel log | `GpuMissing` alert, cordon, drain | Heal, then write the reset line | Passed; alert seen separately |
| 4 | Xid in the kernel log | `fail --mode ecc_uncorrectable --xid 48`, same node | `SysLogsXIDError`, only that node cordoned | Heal, then write the reset line | Passed |
| 5 | NVLink errors | `nvlink-error --links 0,3 250` | Alert names node and GPU, no cordon | `nvlink-error 0` | Passed per GPU, not per link |
| 6 | Three nodes overheat | `temp 142` on all three | Two cordoned, breaker trips, workload survives on the third, alert | Cool, uncordon, reset the breaker | Passed without the alert |
| 7 | NVSentinel fails | Scale `fault-quarantine` to 0 | Workload keeps running, alert | Scale to 1 | Not tested |
| 8 | Not a GPU fault | Deployment with an image that does not exist | Nothing blames a GPU, no cordon | Delete it | Not tested |

The reset line is `GPU reset executed: <GPU UUID>, success: true`, written to `/dev/kmsg` on the affected node.

**Runner rules**

- Check for a healthy start: no cordon, breaker closed, all GPUs present.
- Always run recovery, also after a failure, then check that the cluster is healthy again.
- Never inject through Helm.
- Write `results/<run>/<id>.json` with time to detect, drain and recover. On failure, also save logs, events and node conditions.

## 6. Observability

- Dashboards and alerts live in Git. **Every alert has a runbook**, and a test checks this.
- Alerts always use `max by (hostname, gpu)`, because each GPU appears once per monitoring pod.
- Alerts of our own: `GpuMissing`, `GpuNvlinkErrors`, `GpuEccErrors`, `GpuNodeQuarantined`, `GpuBreakerTripped`, `NvsentinelDown`.
- Turned off, because they cannot work on kind or have no use here: kube-proxy, etcd, scheduler and controller-manager scrapes, and the rules `NodeClockNotSynchronising`, `InfoInhibitor` and `GroupIterationReset`.
- Grafana uses the built-in Prometheus data source. Logs are read through the VictoriaLogs UI, so nothing is downloaded at start.

## 7. SRE agent and scoring

**On hold since 2026-12-28, by the user's decision.** This section is kept so the work can resume without new planning.
When it resumes: 7a needs no model, 7b does.

- **Read-only.** Our own ServiceAccount, not the chart's, which can read logs everywhere. Bash, internet and remediation tools are off.
- **Blind.** Holmes must not learn that the GPUs are simulated. A test asks for everything Holmes can reach and fails if it finds `mokka`, `mock`, `simulat` or `fake`. Two leaks are still open: some log lines, and node fields that show the cluster runs on kind.
- **Answer format**, enforced by a JSON schema: cause class, node, GPU, evidence, recommended action, confidence.
- **Cause classes:** `gpu_thermal`, `gpu_ecc`, `gpu_lost`, `gpu_xid`, `nvlink`, `multi_node`, `health_system`, `not_gpu`, `nothing_wrong`.
- **Score by code:** cause class, node and GPU against the hidden truth. Experiments 0 and 8 are reported separately as false blame.
- **Runs:** at least 3 per experiment, with and without runbooks. Report pass rate, time, cost, model and versions.
- **Cost limit:** the run stops when it is reached. Token prices must be set in the model config, because Holmes reports 0 for unknown models. The limit is your decision, before 7b.
- Log text is untrusted input. One scoring case has a log line that tells the agent what to answer.

## 8. Local CI

`mise run ci`: secret scan, lint, clean `hgx`, experiments 0 to 8, teardown, results file.
`mise run ci:agent`: the same with Holmes and scoring. On hold with milestone 7.

It fails if any experiment fails, if memory goes over 10 GiB, or if anything is left behind. The report includes run time, peak memory and disk use.
Expected time is about 45 minutes. This is an estimate from the spikes: 8 to build, 15 for the baseline, the rest for experiments. Milestone 5 measures it.

## 9. Security

- Charts are pinned by version, and images we choose by digest.
- The gateway settings live only in `.env`, which is git-ignored. They reach the cluster as a Secret and are never printed.
- `gitleaks` runs before every commit and in CI.
- Each component we write has its own ServiceAccount with least privilege. Our namespaces get network policies.
- No employer names, code, hostnames or diagrams.

## 10. Milestones and tasks

Each milestone ends with a green test you can watch.

### M1. Core: cluster and Cilium

**1.1 Tools and entry point**
- Goal: `mise` installs every pinned tool, and the secret scan runs before each commit.
- Files: `mise.toml`, `.gitignore`, `pyproject.toml`, `uv.lock`
- Proof: `mise install && mise run lint && mise run scan`
- Expected: exit 0, "no leaks found"
- Not included: any cluster

**1.2 Runner: up and down**
- Goal: `up` creates the cluster for a scenario with its own kubeconfig, and `down` removes it completely.
- Files: `lab/cli.py`, `lab/cluster.py`, `clusters/hgx.yaml`, `clusters/journald-kmsg.conf`, `mise.toml`
- Read: spikes.md "kind, hgx"
- Proof: `mise run up hgx && mise run down hgx && kind get clusters`
- Expected: four nodes created, then "No kind clusters found"
- Not included: Helm releases. Nodes stay NotReady until 1.3

**1.3 Helmfile with modules, and Cilium**
- Goal: `up` runs helmfile for the scenario, and wrong module combinations are refused.
- Files: `helmfile.yaml.gotmpl`, `scenarios/hgx.yaml`, `values/cilium.yaml`, `lab/scenario.py`, `lab/cluster.py`
- Read: spikes.md "Helmfile draft" and section 8
- Proof: `mise run up hgx --without gpuDra,monitoring,health && kubectl get nodes`
- Expected: four nodes Ready. `gpuDra` plus `gpuPlugin` fails with a clear message
- Not included: the other releases

**1.4 Core check (milestone test)**
- Goal: `check core` tests DNS, ClusterIP and NodePort, and that kube-proxy is absent.
- Files: `lab/checks.py`, `lab/cli.py`, `manifests/check-web.yaml`
- Read: spikes.md section 1
- Proof: `mise run check core`
- Expected: all pass, 0 `KUBE-SVC` rules

### M2. Simulated GPUs with DRA

**2.1 Mokka**
- Goal: each worker shows 8 simulated H100s with unique IDs.
- Files: `helmfile.yaml.gotmpl`, `values/mokka.yaml`, `lab/checks.py`
- Read: spikes.md "Mokka, hgx". Set `kernelLog` on, and use the label `gpu-pool`
- Proof: `mise run check mokka`
- Expected: 24 different GPU UUIDs

**2.2 GPU Operator in `GPUCluster` mode**
- Goal: the operator runs the DRA driver, DCGM and the exporter, and `up` waits until it is ready.
- Files: `helmfile.yaml.gotmpl`, `values/gpu-operator.yaml`, `manifests/deviceclass.yaml`, `lab/cluster.py`
- Read: spikes.md section 2 and the metric list. Allow 10 minutes, because the DCGM image is 2.86 GB
- Proof: `mise run up hgx --without monitoring,health && kubectl get gpucluster`
- Expected: state `ready`, 3 ResourceSlices with 8 devices each

**2.3 GPU check (milestone test)**
- Goal: prove that DRA serves `nvidia.com/gpu` with no device plugin.
- Files: `lab/checks.py`, `manifests/check-gpu.yaml`
- Read: spikes.md section 2
- Proof: `mise run check gpu`
- Expected: 25 pods requested, 24 running, 1 Pending, no device used twice, no device plugin found, NUMA nodes 0 and 1

### M3. Metrics, logs, dashboards, alerts

**3.1 Victoria stack**
- Goal: metrics and logs arrive, and nothing from the Mokka namespace is stored.
- Files: `helmfile.yaml.gotmpl`, `values/victoria.yaml`, `manifests/scrapes.yaml`, `lab/checks.py`
- Read: spikes.md "Monitoring findings" and "Victoria". Also turn off `GroupIterationReset`
- Proof: `mise run check monitoring`
- Expected: no target down, 8 GPUs per node, logs from 4 namespaces, 0 rejected rows, 0 series or logs from `mokka`

**3.2 GPU alerts**
- Goal: `GpuMissing`, `GpuNvlinkErrors` and `GpuEccErrors` exist and load.
- Files: `manifests/alerts-gpu.yaml`, `values/gpu-operator.yaml`, `lab/checks.py`
- Read: spikes.md "GPU alert rules"
- Proof: `mise run check alerts`
- Expected: three rules loaded, none firing

**3.3 Dashboards**
- Goal: one dashboard for GPU health and one for faults and node state, both titled "simulated".
- Files: `dashboards/gpu.json`, `dashboards/faults.json`, `values/victoria.yaml`, `lab/checks.py`
- Proof: `mise run check dashboards`
- Expected: both load through the Grafana API, and every panel query returns data or an expected empty result

**3.4 Quiet baseline (milestone test)**
- Goal: a healthy cluster fires no alert for 15 minutes.
- Files: `lab/checks.py`, `values/victoria.yaml`
- Read: spikes.md "Quiet baseline"
- Proof: `mise run check quiet`
- Expected: 0 alerts, 0 cordons. If a rule fires, find out why. Ask before turning one off

### M4. NVSentinel and experiments 0 to 3

**4.1 NVSentinel**
- Goal: NVSentinel runs in kubernetes mode without cert-manager.
- Files: `helmfile.yaml.gotmpl`, `values/nvsentinel.yaml`, `manifests/namespaces.yaml`, `lab/cluster.py`, `lab/checks.py`
- Read: spikes.md section 3 and "NVSentinel". The namespace label must exist before the install
- Proof: `mise run check health`
- Expected: all pods ready, breaker closed. Restarting one DCGM pod does not cordon its node

**4.2 Experiment runner**
- Goal: run one experiment file from healthy start to healthy end, and write its result.
- Files: `lab/experiment.py`, `lab/inject.py`, `lab/cli.py`, `experiments/01-gpu-overheats.yaml`, `manifests/workload.yaml`
- Read: section 5 of this plan
- Proof: `mise run exp 01`
- Expected: pass, with detect, drain and recover times in the result file

**4.3 Health alerts**
- Goal: `GpuNodeQuarantined`, `GpuBreakerTripped` and `NvsentinelDown` exist and load.
- Files: `manifests/alerts-health.yaml`, `experiments/01-gpu-overheats.yaml`, `lab/checks.py`
- Read: NVSentinel `docs/METRICS.md`, fault-quarantine tables
- Proof: `mise run check alerts && mise run exp 01`
- Expected: six rules loaded, and `GpuNodeQuarantined` fires during the experiment

**4.4 Experiments 0, 2 and 3 (milestone test)**
- Goal: the first four experiments pass one after another.
- Files: `experiments/00-nothing-wrong.yaml`, `experiments/02-ecc.yaml`, `experiments/03-gpu-lost.yaml`, `lab/inject.py`
- Read: spikes.md section 3 (reset line)
- Proof: `mise run exp 00 01 02 03`
- Expected: four passes, breaker still closed, no other node cordoned

### M5. `mise run ci`

**5.1 One command**
- Goal: `ci` runs scan, lint, clean build, experiments and teardown, and always cleans up.
- Files: `lab/ci.py`, `lab/cli.py`, `mise.toml`
- Proof: `mise run ci; kind get clusters`
- Expected: exit 0, no clusters left. A forced failure exits non-zero, keeps logs and still cleans up

**5.2 Measurements (milestone test)**
- Goal: the report shows run time, peak memory and disk use, and fails over 10 GiB.
- Files: `lab/measure.py`, `lab/ci.py`
- Proof: `mise run ci && jq .summary results/latest/summary.json`
- Expected: all three values present, peak under 10 GiB

**5.3 Network policies**
- Goal: the monitoring and NVSentinel namespaces accept only the traffic they need.
- Files: `manifests/netpol-monitoring.yaml`, `manifests/netpol-nvsentinel.yaml`, `lab/checks.py`
- Read: NVSentinel chart value `networkPolicy`. It was off in the spikes
- Proof: `mise run check netpol && mise run ci`
- Expected: a pod in another namespace is blocked, and CI stays green. **Architect review**

### M6. Remaining experiments and runbooks

**6.1 Experiments 4 and 5**
- Goal: Xid and NVLink faults are found.
- Files: `experiments/04-xid.yaml`, `experiments/05-nvlink.yaml`, `lab/inject.py`
- Proof: `mise run exp 04 05`
- Expected: both pass. The NVLink alert names node and GPU

**6.2 Name the NVLink links**
- Goal: find out whether the exporter can export DCGM fields 400-428, and add the link to the alert if it can.
- Files: `values/gpu-operator.yaml`, `manifests/alerts-gpu.yaml`, `experiments/05-nvlink.yaml`
- Read: spikes.md section 3. Time limit: one session
- Proof: `mise run exp 05`
- Expected: the alert names links 0 and 3. If the exporter cannot do it, report that and keep the per-GPU alert. The runbook then shows `dcgmi nvlink -e`

**6.3 Experiments 6, 7 and 8**
- Goal: many failures, a failed health system and a non-GPU fault behave as expected.
- Files: `experiments/06-many-nodes.yaml`, `experiments/07-health-down.yaml`, `experiments/08-bad-image.yaml`, `lab/inject.py`, `lab/experiment.py`
- Read: spikes.md "Circuit breaker". Uncordon before resetting
- Proof: `mise run exp 06 07 08`
- Expected: three passes. In 6, exactly two nodes are cordoned and the workload still runs

**6.4 and 6.5 Runbooks, three alerts per task**
- Goal: each alert has a runbook with meaning, checks, recovery and how to confirm.
- Files: `runbooks/<alert>/SKILL.md` for three alerts, plus the matching alert file for the link
- Read: Holmes `docs/reference/skills.md`. Do not mention the simulation, because the agent reads these
- Proof: `mise run check runbooks`
- Expected: every alert links to an existing runbook

**6.6 Full CI (milestone test)**
- Goal: `ci` runs experiments 0 to 8.
- Files: `lab/ci.py`, `lab/checks.py`
- Proof: `mise run ci`
- Expected: nine passes

### M7a. SRE agent, without a model. ON HOLD

**7.1 Holmes, locked down**
- Goal: Holmes runs with our own read-only access.
- Files: `helmfile.yaml.gotmpl`, `values/holmes.yaml`, `manifests/holmes-rbac.yaml`, `manifests/netpol-holmes.yaml`, `lab/checks.py`
- Read: spikes.md section 6 and "Holmes access"
- Proof: `mise run check agent-access`
- Expected: allowed and denied actions match the list in spikes.md. **Architect review**

**7.2 Blind test**
- Goal: prove that nothing Holmes can reach reveals the simulation.
- Files: `lab/blind.py`, `values/victoria.yaml`, `lab/cli.py`
- Read: spikes.md "Where the simulation leaks"
- Proof: `mise run check blind`
- Expected: 0 hits in Kubernetes objects, metrics, logs and runbooks. Node fields that only show kind are listed separately

**7.3 Questions and scoring (milestone test)**
- Goal: turn an answer into a score, tested with recorded answers.
- Files: `lab/agent.py`, `lab/score.py`, `lab/answer.schema.json`, `tests/test_score.py`, `tests/answers.json`
- Read: section 7 of this plan, Holmes `docs/reference/http-api.md`
- Proof: `mise run test`
- Expected: correct, wrong-cause, wrong-node, false-blame, invalid-JSON and injected-instruction answers all score as intended
- Not included: calling a model

### M7b. SRE agent, with a model. ON HOLD

**7.4 First answer**
- Goal: finish spike 6. Holmes answers one question using both metrics and logs.
- Files: `.env.example`, `values/holmes.yaml`, `lab/cluster.py`
- Proof: `mise run ask 01`
- Expected: valid JSON, and the tool list shows a VictoriaMetrics and a VictoriaLogs call. The key appears in no output. **Architect review**

**7.5 Agent CI (milestone test)**
- Goal: `ci:agent` scores every experiment 3 times, with and without runbooks, and stops at the cost limit.
- Files: `lab/ci.py`, `lab/agent.py`, `lab/score.py`, `mise.toml`
- Proof: `mise run ci:agent`
- Expected: a results table with pass rate, false blame, time and cost. A very low cost limit stops the run

### M8. `rack` and `sharing`

**8.1 Rack**
- Goal: `up rack` gives simulated NICs, NVLink domains and ComputeDomain.
- Files: `clusters/rack.yaml`, `scenarios/rack.yaml`, `values/mokka-rack.yaml`, `values/rack.yaml`, `helmfile.yaml.gotmpl`
- Read: spikes.md section 4. Needs access to `developer.download.nvidia.com`
- Proof: `mise run up rack && kubectl get resourceslices`
- Expected: GPU and NIC slices for three workers

**8.2 Rack check (milestone test)**
- Goal: one claim gets a GPU and a NIC on one NUMA node, and a two-node ComputeDomain becomes Ready.
- Files: `lab/checks.py`, `manifests/check-gpu-nic.yaml`, `manifests/check-domain.yaml`
- Proof: `mise run check rack`
- Expected: both pass. The report states that no RDMA or NVLink traffic was tested

**8.3 Sharing**
- Goal: `up sharing` offers MIG slices through the device plugin, or whole GPUs with allocation-aware memory.
- Files: `clusters/sharing.yaml`, `scenarios/sharing.yaml`, `values/mokka-sharing.yaml`, `manifests/device-plugin.yaml`, `lab/cluster.py`
- Read: spikes.md section 4b. MIG and allocation-aware memory need separate runs. **Architect review**: the plugin is privileged
- Proof: `mise run up sharing && kubectl get nodes -o yaml | grep nvidia.com/gpu`
- Expected: 14 slices from 2 GPUs

**8.4 Sharing check (milestone test)**
- Goal: test MIG and allocation-aware memory.
- Files: `lab/checks.py`, `manifests/check-slices.yaml`
- Proof: `mise run check sharing`
- Expected: 14 pods with 14 different slices and a 15th Pending. In whole-GPU mode, used memory rises and returns to 0

### M9. README with results

**9.1 README (milestone test)**
- Goal: a newcomer can run the lab, see real results and know what is simulated.
- Files: `README.md`
- Proof: follow it from a fresh clone, then `mise run scan`
- Expected: works as written. It states that NVIDIA does not officially support whole-GPU allocation through its DRA driver yet, and that `GPUCluster` mode is experimental
- Re-check both statements with NVIDIA's current docs first

## 11. Risks

| Risk | What we do |
|---|---|
| `GPUCluster` mode is experimental and may change | Pin the version. `check gpu` shows a break at once |
| Mokka breaks things before 1.0, and fixes only the latest release | Upgrade in its own change, with `ci` as the gate |
| `hgx` with Holmes is only 0.8 GiB under the limit | Measure in 7.4. Lower Holmes's limit first |
| Each GPU node downloads the 2.86 GB DCGM image | Measure in M5. If it is too slow, add a local image cache as its own decision |
| An injected Xid is visible to every kind cluster on the machine | Only one worker reads the kernel log. Do not run other GPU labs at the same time |
| Holmes is on hold | M8 and M9 do not depend on it. The README says the agent part is not built |

## 12. Later, not now

| Step | What changes | What is ready |
|---|---|---|
| Flux | Each helmfile release becomes a `HelmRelease` using the same values files, and modules become Kustomizations. The runner stops calling helmfile and waits for Flux | Values and manifests are plain files, with no logic in the runner |
| Public repository with signed artifacts | Full history scan, licence, signed OCI artifacts for manifests, and a check of every simulated claim | Pins, digests, secret scan, no private names |
| Hosted CI | A workflow that calls `mise run ci`. Needs a runner with about 10 GiB free and enough disk. Kernel-log tests must be tried there first | One command, no Mac-only steps in the lab |
| Real GPU nodes | Turn Mokka off, turn the real driver on, and review AICR again | Mokka is one release, used only by the core module |

## 13. Decisions made

| Date | Decision |
|---|---|
| 2026-12-28 | Plan approved. Local commits after each reviewed task, no pushes |
| 2026-12-28 | mise upgraded, because 2026.11.9 from Homebrew could not verify tool signatures |
| 2026-12-28 | Holmes is on hold. Before it resumes: choose the model source and a cost limit per run |
