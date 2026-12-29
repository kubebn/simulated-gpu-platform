import dataclasses
import os
import re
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
    "nvidia-dcgm-dra",
    "nvidia-dcgm-exporter-dra",
)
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


def wait_for_gpu_operator(scenario: str) -> None:
    kubectl_in_lab(scenario, ["apply", "-f", str(DEVICECLASS_MANIFEST)])
    # The GPUCluster comes from the chart, but its status is filled in by the operator later.
    kubectl_in_lab(scenario, ["wait", "--for=create", GPU_CLUSTER, f"--timeout={GPU_CLUSTER_TIMEOUT}"])
    kubectl_in_lab(
        scenario,
        ["wait", "--for=jsonpath={.status.state}=ready", GPU_CLUSTER, f"--timeout={GPU_CLUSTER_TIMEOUT}"],
    )
    # rollout status accepts a DaemonSet that has no pods yet, so wait for the real number of workers.
    workers = worker_count(scenario)
    for daemonset in GPU_DAEMONSETS:
        target = [f"daemonset/{daemonset}", "-n", GPU_OPERATOR_NAMESPACE, f"--timeout={GPU_CLUSTER_TIMEOUT}"]
        kubectl_in_lab(scenario, ["wait", "--for=create", *target])
        kubectl_in_lab(scenario, ["wait", f"--for=jsonpath={{.status.numberReady}}={workers}", *target])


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


def install_nvsentinel(scenario: str, loaded: Scenario) -> None:
    # The namespace needs a label before the chart is installed, or its ResourceClaimTemplate is rejected.
    kubectl_in_lab(scenario, ["apply", "-f", str(NAMESPACES_MANIFEST)])
    helmfile_sync(scenario, loaded, f"name={NVSENTINEL_RELEASE}")
    wait_for_nvsentinel(scenario)


def install_and_wait(scenario: str, loaded: Scenario) -> None:
    helmfile_sync(scenario, loaded, f"name!={NVSENTINEL_RELEASE}")
    kubectl_in_lab(scenario, ["wait", "--for=condition=Ready", "node", "--all", "--timeout=180s"])
    if loaded.modules.monitoring:
        wait_for_monitoring(scenario, loaded)
        load_dashboards(scenario, loaded)
        apply_network_policies(scenario, "monitoring")
    if loaded.modules.gpuDra:
        wait_for_gpu_operator(scenario)
        apply_network_policies(scenario, "gpuDra")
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
