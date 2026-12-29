import dataclasses
import os
import re
import time
from pathlib import Path

import yaml

from lab import cache
from lab.command import CommandError, run_command
from lab.scenario import REPO_ROOT, LabError, Scenario, load_scenario, validate, without

SCENARIO_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
DEVICECLASS_MANIFEST = REPO_ROOT / "manifests" / "deviceclass.yaml"
GPU_OPERATOR_NAMESPACE = "gpu-operator"
GPU_CLUSTER = "gpucluster/gpu-cluster"
GPU_CLUSTER_TIMEOUT = "600s"
GPU_DAEMONSETS = (
    "nvidia-dra-driver-kubelet-plugin",
    "nvidia-dra-validator",
)
# Only installed when monitoring or health is on (helmfile.yaml.gotmpl).
DCGM_DAEMONSETS = (
    "nvidia-dcgm-dra",
    "nvidia-dcgm-exporter-dra",
)
CILIUM_RELEASE = "cilium"
MOKKA_RELEASE = "nvml-mock"
MOKKA_NAMESPACE = "mokka"
MOKKA_SELECTOR = "app.kubernetes.io/name=nvml-mock"
MOKKA_CONTAINER = "node-agent"
# Mokka stages the IMEX binaries here after its install returns, once the download from NVIDIA has landed.
IMEX_BINARY = "/var/lib/nvml-mock/driver/usr/bin/nvidia-imex.real"
IMEX_STAGED = "staged"
IMEX_MISSING = "missing"
IMEX_TIMEOUT_SECONDS = 600
IMEX_POLL_SECONDS = 5
DRANET_NAMESPACE = "dranet"
DRANET_DAEMONSET = "dranet"
DRANET_TIMEOUT = "600s"
DEVICE_PLUGIN_NAMESPACE = "kube-system"
DEVICE_PLUGIN_DAEMONSET = "nvidia-device-plugin-mock"
DEVICE_PLUGIN_TIMEOUT = "600s"
# The dot in the resource name has to be escaped in a JSONPath.
ALLOCATABLE_GPUS = r"{.status.allocatable.nvidia\.com/gpu}"
MONITORING_NAMESPACE = "monitoring"
NVSENTINEL_NAMESPACE = "nvsentinel"
NVSENTINEL_RELEASE = "nvsentinel"
NVSENTINEL_TIMEOUT = "600s"
# One pod on every worker.
NVSENTINEL_WORKER_DAEMONSETS = (
    "gpu-health-monitor-dcgm-4.x",
    "nvidia-metadata-collector",
    "pod-device-mapper",
    "syslog-health-monitor-regular",
)
# One pod on every node, the control plane included.
NVSENTINEL_NODE_DAEMONSET = "platform-connectors"
# By design no pod: it selects kata nodes, and there are none.
NVSENTINEL_KATA_DAEMONSET = "syslog-health-monitor-kata"
MANIFESTS = REPO_ROOT / "manifests"
NAMESPACES_MANIFEST = MANIFESTS / "namespaces.yaml"
DRANET_DEVICECLASS_MANIFEST = MANIFESTS / "deviceclass-dranet.yaml"
# The two variants of the sharing scenario (module mig): slices of every board, or whole boards.
DEVICE_PLUGIN_MIG_MANIFEST = MANIFESTS / "device-plugin.yaml"
DEVICE_PLUGIN_WHOLE_MANIFEST = MANIFESTS / "device-plugin-whole.yaml"
MOKKA_MIG_VALUES = REPO_ROOT / "values" / "mokka-mig.yaml"
# Applied when monitoring and the module are on.
MONITORING_MODULE_MANIFESTS: dict[str, tuple[Path, ...]] = {
    "gpuDra": (MANIFESTS / "scrapes-gpu.yaml", MANIFESTS / "alerts-gpu.yaml"),
    "health": (MANIFESTS / "scrapes-health.yaml", MANIFESTS / "alerts-health.yaml"),
}
# Ingress network policies of a namespace, applied when its module is on and the workloads are running:
# applied earlier, they could block the installation (NVSentinel would see DCGM unreachable and cordon nodes).
NETWORK_POLICY_MANIFESTS: dict[str, Path] = {
    "monitoring": MANIFESTS / "netpol-monitoring.yaml",
    "gpuDra": MANIFESTS / "netpol-gpu-operator.yaml",
    "health": MANIFESTS / "netpol-nvsentinel.yaml",
}
# Grafana's dashboard sidecar loads every ConfigMap with this label; a file needs its module to be on.
DASHBOARDS = REPO_ROOT / "dashboards"
DASHBOARD_MODULES: dict[Path, str | None] = {
    DASHBOARDS / "gpu.json": "gpuDra",
    DASHBOARDS / "faults.json": None,
}
DASHBOARD_LABEL = "grafana_dashboard=1"
MONITORING_TIMEOUT = "600s"
# The operator creates the workloads of these resources after the chart is installed.
MONITORING_CUSTOM_RESOURCES = ("vmsingle/vm", "vmagent/vm", "vmalert/vm", "vlagent/vm")
# vlsingle reports no status, so its Deployment is waited for instead.
VLSINGLE_DEPLOYMENT = "deployment/vlsingle-vm"


class UnknownScenarioError(LabError):
    pass


class ClusterExistsError(LabError):
    pass


class ClusterSetupError(LabError):
    pass


class ImexNotStagedError(LabError):
    pass


class MigValuesError(LabError):
    pass


def scenario_config(scenario: str) -> Path:
    config = REPO_ROOT / "clusters" / f"{scenario}.yaml"
    if SCENARIO_PATTERN.fullmatch(scenario) is None or not config.is_file():
        raise UnknownScenarioError(f"unknown scenario {scenario!r}: {config} does not exist")
    return config


def worker_count(scenario: str) -> int:
    document = yaml.safe_load(scenario_config(scenario).read_text())
    return sum(1 for node in document["nodes"] if node["role"] == "worker")


def kubeconfig_path(scenario: str) -> Path:
    return REPO_ROOT / ".kube" / f"{scenario}.config"


def run_kind(args: list[str]) -> str:
    return run_command(["kind", *args], os.environ)


def tool_env(scenario: str) -> dict[str, str]:
    # helmfile registers its repositories in the Helm config; keep them out of the user's global one.
    helm_dir = REPO_ROOT / ".kube" / "helm"
    return {
        **os.environ,
        "KUBECONFIG": str(kubeconfig_path(scenario)),
        "HELM_REPOSITORY_CONFIG": str(helm_dir / "repositories.yaml"),
        "HELM_REPOSITORY_CACHE": str(helm_dir / "cache"),
    }


def cluster_exists(scenario: str) -> bool:
    return scenario in run_kind(["get", "clusters"]).split()


def modules_state_values(scenario: Scenario) -> list[str]:
    args: list[str] = []
    for field in dataclasses.fields(scenario.modules):
        value = "true" if getattr(scenario.modules, field.name) else "false"
        args += ["--state-values-set", f"modules.{field.name}={value}"]
    return args


def nvsentinel_daemonsets(workers: int) -> dict[str, int]:
    expected = {name: workers for name in NVSENTINEL_WORKER_DAEMONSETS}
    return {**expected, NVSENTINEL_NODE_DAEMONSET: workers + 1, NVSENTINEL_KATA_DAEMONSET: 0}


def kubectl_in_lab(scenario: str, args: list[str]) -> str:
    return run_command(["kubectl", "--context", f"kind-{scenario}", *args], tool_env(scenario))


def wait_for_gpu_operator(scenario: str, loaded: Scenario) -> None:
    kubectl_in_lab(scenario, ["apply", "-f", str(DEVICECLASS_MANIFEST)])
    # The GPUCluster comes from the chart, but its status is filled in by the operator later.
    kubectl_in_lab(scenario, ["wait", "--for=create", GPU_CLUSTER, f"--timeout={GPU_CLUSTER_TIMEOUT}"])
    kubectl_in_lab(
        scenario,
        ["wait", "--for=jsonpath={.status.state}=ready", GPU_CLUSTER, f"--timeout={GPU_CLUSTER_TIMEOUT}"],
    )
    # rollout status accepts a DaemonSet that has no pods yet, so wait for the real number of workers.
    workers = worker_count(scenario)
    dcgm = DCGM_DAEMONSETS if loaded.modules.monitoring or loaded.modules.health else ()
    for daemonset in (*GPU_DAEMONSETS, *dcgm):
        target = [f"daemonset/{daemonset}", "-n", GPU_OPERATOR_NAMESPACE, f"--timeout={GPU_CLUSTER_TIMEOUT}"]
        kubectl_in_lab(scenario, ["wait", "--for=create", *target])
        kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.numberReady}}={workers}", *target])


def imex_staging(scenario: str) -> dict[str, str]:
    command = f"test -f {IMEX_BINARY} && echo {IMEX_STAGED} || echo {IMEX_MISSING}"
    pods = kubectl_in_lab(
        scenario, ["get", "pods", "-n", MOKKA_NAMESPACE, "-l", MOKKA_SELECTOR, "-o", "name"]
    ).split()
    states: dict[str, str] = {}
    for pod in pods:
        exec_args = ["exec", "-n", MOKKA_NAMESPACE, pod, "-c", MOKKA_CONTAINER, "--", "sh", "-c", command]
        state = kubectl_in_lab(scenario, exec_args).strip()
        if state not in (IMEX_STAGED, IMEX_MISSING):
            raise ImexNotStagedError(f"{pod}: expected {IMEX_STAGED!r} or {IMEX_MISSING!r}, got {state!r}")
        states[pod] = state
    return states


def wait_for_imex(scenario: str) -> None:
    # Each node downloads the IMEX package from NVIDIA after Mokka is Ready and stages it when the download
    # lands. A pod created before that gets no simulated driver, so nothing may be installed until it is done.
    workers = worker_count(scenario)
    deadline = time.monotonic() + IMEX_TIMEOUT_SECONDS
    while True:
        states = imex_staging(scenario)
        if len(states) == workers and all(state == IMEX_STAGED for state in states.values()):
            return
        if time.monotonic() >= deadline:
            raise ImexNotStagedError(
                f"IMEX not staged on every worker within {IMEX_TIMEOUT_SECONDS}s: "
                f"expected {workers} Mokka pods "
                f"with {IMEX_BINARY}, got {states}; the nodes need to reach developer.download.nvidia.com"
            )
        time.sleep(IMEX_POLL_SECONDS)


def wait_for_dranet(scenario: str) -> None:
    kubectl_in_lab(scenario, ["apply", "-f", str(DRANET_DEVICECLASS_MANIFEST)])
    # dranet tolerates every taint, so it runs on the control plane too. rollout status accepts a DaemonSet
    # that has no pods yet, so wait for the real number of nodes.
    nodes = worker_count(scenario) + 1
    target = [f"daemonset/{DRANET_DAEMONSET}", "-n", DRANET_NAMESPACE, f"--timeout={DRANET_TIMEOUT}"]
    kubectl_in_lab(scenario, ["wait", "--for=create", *target])
    kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.desiredNumberScheduled}}={nodes}", *target])
    kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.numberReady}}={nodes}", *target])


@dataclasses.dataclass(frozen=True)
class MigLayout:
    profile: str
    slices_per_gpu: int


def mig_layout() -> MigLayout:
    document = yaml.safe_load(MOKKA_MIG_VALUES.read_text())
    gpu = document.get("gpu") if isinstance(document, dict) else None
    mig = gpu.get("mig") if isinstance(gpu, dict) else None
    instances = mig.get("gpuInstances") if isinstance(mig, dict) else None
    if not isinstance(instances, list) or len(instances) != 1 or not isinstance(instances[0], dict):
        raise MigValuesError(
            f"{MOKKA_MIG_VALUES}: expected gpu.mig.gpuInstances with exactly one entry, got {document!r}"
        )
    profile = instances[0].get("profile")
    count = instances[0].get("count")
    if not isinstance(profile, str) or isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise MigValuesError(
            f"{MOKKA_MIG_VALUES}: gpuInstances[0] needs a string profile and an integer count of at least 1, "
            f"got {instances[0]!r}"
        )
    return MigLayout(profile=profile, slices_per_gpu=count)


def device_plugin_allocatable(loaded: Scenario) -> int:
    if loaded.modules.mig:
        return loaded.gpusPerNode * mig_layout().slices_per_gpu
    return loaded.gpusPerNode


def install_device_plugin(scenario: str, loaded: Scenario) -> None:
    manifest = DEVICE_PLUGIN_MIG_MANIFEST if loaded.modules.mig else DEVICE_PLUGIN_WHOLE_MANIFEST
    kubectl_in_lab(scenario, ["apply", "-f", str(manifest)])
    timeout = f"--timeout={DEVICE_PLUGIN_TIMEOUT}"
    kubectl_in_lab(
        scenario,
        ["rollout", "status", f"daemonset/{DEVICE_PLUGIN_DAEMONSET}", "-n", DEVICE_PLUGIN_NAMESPACE, timeout],
    )
    # A Ready plugin pod has not necessarily registered with the kubelet yet: wait for the real number.
    expected = device_plugin_allocatable(loaded)
    kubectl_in_lab(
        scenario,
        [
            "wait",
            f"--for=jsonpath={ALLOCATABLE_GPUS}={expected}",
            "node",
            "-l",
            f"gpu-pool={loaded.profile}",
            timeout,
        ],
    )


def apply_monitoring_manifests(scenario: str, module: str) -> None:
    for manifest in MONITORING_MODULE_MANIFESTS[module]:
        kubectl_in_lab(scenario, ["apply", "-f", str(manifest)])


def apply_network_policies(scenario: str, module: str) -> None:
    kubectl_in_lab(scenario, ["apply", "-f", str(NETWORK_POLICY_MANIFESTS[module])])


def wait_for_monitoring(scenario: str, loaded: Scenario) -> None:
    if loaded.modules.gpuDra:
        apply_monitoring_manifests(scenario, "gpuDra")
    for resource in MONITORING_CUSTOM_RESOURCES:
        target = [resource, "-n", MONITORING_NAMESPACE, f"--timeout={MONITORING_TIMEOUT}"]
        kubectl_in_lab(scenario, ["wait", "--for=create", *target])
        kubectl_in_lab(scenario, ["wait", "--for=jsonpath={.status.updateStatus}=operational", *target])
    vlsingle = [VLSINGLE_DEPLOYMENT, "-n", MONITORING_NAMESPACE, f"--timeout={MONITORING_TIMEOUT}"]
    kubectl_in_lab(scenario, ["wait", "--for=create", *vlsingle])
    # The workloads exist now, so the lists below are complete.
    kinds = "deployments,statefulsets"
    for workload in kubectl_in_lab(
        scenario, ["get", kinds, "-n", MONITORING_NAMESPACE, "-o", "name"]
    ).split():
        kubectl_in_lab(
            scenario,
            ["rollout", "status", workload, "-n", MONITORING_NAMESPACE, f"--timeout={MONITORING_TIMEOUT}"],
        )
    # rollout status accepts a DaemonSet that has no pods yet, so wait for one pod on every node.
    nodes = worker_count(scenario) + 1
    for daemonset in kubectl_in_lab(
        scenario, ["get", "daemonsets", "-n", MONITORING_NAMESPACE, "-o", "name"]
    ).split():
        target = [daemonset, "-n", MONITORING_NAMESPACE, f"--timeout={MONITORING_TIMEOUT}"]
        kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.numberReady}}={nodes}", *target])


def wait_for_nvsentinel(scenario: str) -> None:
    namespace = ["-n", NVSENTINEL_NAMESPACE, f"--timeout={NVSENTINEL_TIMEOUT}"]
    # rollout status accepts a DaemonSet that has no pods yet, so wait for the real numbers.
    for daemonset, pods in nvsentinel_daemonsets(worker_count(scenario)).items():
        target = [f"daemonset/{daemonset}", *namespace]
        kubectl_in_lab(
            scenario, ["wait", f"--for=jsonpath={{.status.desiredNumberScheduled}}={pods}", *target]
        )
        kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.numberReady}}={pods}", *target])
    kubectl_in_lab(scenario, ["wait", "--for=condition=Available", "deployment", "--all", *namespace])


def load_dashboards(scenario: str, loaded: Scenario) -> None:
    for dashboard, module in DASHBOARD_MODULES.items():
        if module is None or getattr(loaded.modules, module):
            name = f"dashboard-{dashboard.stem}"
            target = ["-n", MONITORING_NAMESPACE]
            kubectl_in_lab(
                scenario, ["create", "configmap", name, *target, f"--from-file={dashboard.name}={dashboard}"]
            )
            kubectl_in_lab(scenario, ["label", "configmap", name, *target, DASHBOARD_LABEL])


def helmfile_sync(scenario: str, loaded: Scenario, selector: str) -> None:
    command = ["helmfile", "--environment", scenario, *modules_state_values(loaded)]
    run_command([*command, "--selector", selector, "sync"], tool_env(scenario))


def drop_old_node_logs(scenario: str) -> None:
    # The kernel log belongs to the Docker VM and outlives a cluster, so a new node reads the Xids of earlier
    # experiments into its journal. NVSentinel would replay them, and cordon and drain a healthy node.
    for node in run_kind(["get", "nodes", "--name", scenario]).split():
        run_command(["docker", "exec", node, "journalctl", "--rotate", "--vacuum-size=1"], os.environ)


def install_nvsentinel(scenario: str, loaded: Scenario) -> None:
    drop_old_node_logs(scenario)
    # The namespace needs a label before the chart is installed, or its ResourceClaimTemplate is rejected.
    kubectl_in_lab(scenario, ["apply", "-f", str(NAMESPACES_MANIFEST)])
    helmfile_sync(scenario, loaded, f"name={NVSENTINEL_RELEASE}")
    wait_for_nvsentinel(scenario)


def install_releases(scenario: str, loaded: Scenario) -> None:
    if not loaded.modules.computeDomain:
        helmfile_sync(scenario, loaded, f"name!={NVSENTINEL_RELEASE}")
        return
    # Mokka stages IMEX after its install returns, and whatever starts before that, GPU Operator and dranet
    # included, runs without the simulated driver until it is recreated. So Mokka goes first, alone.
    helmfile_sync(scenario, loaded, f"name={CILIUM_RELEASE}")
    helmfile_sync(scenario, loaded, f"name={MOKKA_RELEASE}")
    wait_for_imex(scenario)
    helmfile_sync(
        scenario,
        loaded,
        f"name!={CILIUM_RELEASE},name!={MOKKA_RELEASE},name!={NVSENTINEL_RELEASE}",
    )


def install_and_wait(scenario: str, loaded: Scenario) -> None:
    install_releases(scenario, loaded)
    kubectl_in_lab(scenario, ["wait", "--for=condition=Ready", "node", "--all", "--timeout=180s"])
    if loaded.modules.monitoring:
        wait_for_monitoring(scenario, loaded)
        load_dashboards(scenario, loaded)
        apply_network_policies(scenario, "monitoring")
    if loaded.modules.gpuDra:
        wait_for_gpu_operator(scenario, loaded)
        apply_network_policies(scenario, "gpuDra")
    if loaded.modules.nic:
        wait_for_dranet(scenario)
    if loaded.modules.gpuPlugin:
        install_device_plugin(scenario, loaded)
    # NVSentinel comes last: while DCGM is still starting it would see it fail and cordon healthy nodes.
    if loaded.modules.health:
        install_nvsentinel(scenario, loaded)
        apply_network_policies(scenario, "health")
        # Loaded any earlier, NvsentinelDown would fire on every build.
        if loaded.modules.monitoring:
            apply_monitoring_manifests(scenario, "health")


def up(scenario: str, without_modules: tuple[str, ...]) -> None:
    config = scenario_config(scenario)
    loaded = without(load_scenario(scenario), without_modules)
    validate(loaded)
    if cluster_exists(scenario):
        raise ClusterExistsError(f"kind cluster {scenario!r} already exists; run 'down {scenario}' first")
    kubeconfig = kubeconfig_path(scenario)
    kubeconfig.parent.mkdir(exist_ok=True)
    run_kind(
        [
            "create",
            "cluster",
            "--name",
            scenario,
            "--config",
            str(config),
            "--kubeconfig",
            str(kubeconfig),
        ]
    )
    try:
        cache.ensure_running()
        install_and_wait(scenario, loaded)
    except CommandError as error:
        raise ClusterSetupError(
            f"{error}\ncluster {scenario!r} is left running for debugging "
            f"(KUBECONFIG={kubeconfig}); remove it with: mise run down {scenario}"
        ) from error


def down(scenario: str) -> None:
    scenario_config(scenario)
    kubeconfig = kubeconfig_path(scenario)
    if cluster_exists(scenario):
        run_kind(["delete", "cluster", "--name", scenario, "--kubeconfig", str(kubeconfig)])
    kubeconfig.unlink(missing_ok=True)
