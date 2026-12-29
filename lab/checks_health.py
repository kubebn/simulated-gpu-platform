import re
import time

from lab.checking import Check, CheckFailedError, node_labels, pod_ready, run_checks, worker_names
from lab.checks_alerts import check_quiet, namespace_exists
from lab.checks_monitoring import MONITORING_NAMESPACE, metric_query, sample_labels, wait_until_ok
from lab.cluster import NVSENTINEL_NAMESPACE, nvsentinel_daemonsets, worker_count
from lab.kube import (
    JsonObject,
    Lab,
    as_int,
    as_list,
    as_object,
    as_str,
    field,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    nodes,
    pod_node,
)
from lab.scenario import LabError

CIRCUIT_BREAKER_CONFIGMAP = "circuit-breaker"
CIRCUIT_BREAKER_CLOSED = "CLOSED"
BREAKER_METRIC = "fault_quarantine_breaker_state"
CERT_MANAGER_CRD_SUFFIX = "cert-manager.io"
CERT_MANAGER_NAMESPACE = "cert-manager"
DATABASE_POD = re.compile(r"mongo|postgres|percona")
NODE_HEALTH_RESOURCE = "nodehealths.healthevents.dgxc.nvidia.com"
# Node labels of fault-quarantine (its labelPrefix and its state label); a healthy node has none.
QUARANTINE_LABELS = (
    "k8saas.nvidia.com/cordon-by",
    "k8saas.nvidia.com/cordon-reason",
    "k8saas.nvidia.com/cordon-timestamp",
    "dgxc.nvidia.com/nvsentinel-state",
)
# NVSentinel reports faults as node conditions of these types; a condition with status True is a fault.
FAULT_CONDITION_PREFIXES = ("Gpu", "SysLog")
DCGM_NAMESPACE = "gpu-operator"
DCGM_DAEMONSET = "nvidia-dcgm-dra"
DCGM_REPLACEMENT_SECONDS = 300
DCGM_OBSERVE_SECONDS = 90
POLL_SECONDS = 5


class HealthModuleOffError(LabError):
    pass


def count(value: object, where: str) -> int:
    # Kubernetes leaves a status counter out when it is 0.
    return 0 if value is None else as_int(value, where)


def owner_kind(pod: JsonObject) -> str:
    owners = as_list(field(pod, "metadata", "ownerReferences"), "metadata.ownerReferences")
    return as_str(as_object(owners[0], "metadata.ownerReferences[0]").get("kind"), "ownerReferences[0].kind")


def nvsentinel_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", NVSENTINEL_NAMESPACE]))


def daemonset_problems(lab: Lab) -> list[str]:
    expected = nvsentinel_daemonsets(worker_count(lab.scenario))
    found = {
        item_name(item): item
        for item in list_items(kubectl_json(lab, ["get", "daemonsets", "-n", NVSENTINEL_NAMESPACE]))
    }
    problems: list[str] = []
    if set(found) != set(expected):
        problems.append(f"DaemonSets {sorted(found)}, expected {sorted(expected)}")
    for name, pods in expected.items():
        if name in found:
            status = as_object(found[name].get("status"), f"daemonset {name} status")
            desired = count(status.get("desiredNumberScheduled"), "status.desiredNumberScheduled")
            ready = count(status.get("numberReady"), "status.numberReady")
            if desired != pods or ready != pods:
                problems.append(f"DaemonSet {name}: {ready} ready of {desired} desired, expected {pods}")
    return problems


def deployment_problems(lab: Lab) -> list[str]:
    deployments = list_items(kubectl_json(lab, ["get", "deployments", "-n", NVSENTINEL_NAMESPACE]))
    if not deployments:
        return ["no Deployments in the namespace"]
    problems: list[str] = []
    for deployment in deployments:
        status = as_object(deployment.get("status"), "deployment status")
        wanted = as_int(field(deployment, "spec", "replicas"), "spec.replicas")
        available = count(status.get("availableReplicas"), "status.availableReplicas")
        if wanted < 1 or available != wanted:
            problems.append(f"Deployment {item_name(deployment)}: {available} available of {wanted} wanted")
    return problems


def pod_problems(lab: Lab) -> list[str]:
    workers = set(worker_names(lab))
    problems: list[str] = []
    for pod in nvsentinel_pods(lab):
        if not pod_ready(pod):
            problems.append(f"pod {item_name(pod)} is not Ready")
        if pod_node(pod) in workers and owner_kind(pod) != "DaemonSet":
            problems.append(f"pod {item_name(pod)} on worker {pod_node(pod)} is not a DaemonSet pod")
    return problems


def check_workloads(lab: Lab) -> None:
    problems = [*daemonset_problems(lab), *deployment_problems(lab), *pod_problems(lab)]
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_no_cert_manager_no_database(lab: Lab) -> None:
    problems: list[str] = []
    crds = kubectl(lab, ["get", "crd", "-o", "name"]).split()
    cert_manager_crds = [crd for crd in crds if crd.endswith(f".{CERT_MANAGER_CRD_SUFFIX}")]
    if cert_manager_crds:
        problems.append(f"cert-manager CRDs: {cert_manager_crds}")
    if kubectl(lab, ["get", "namespace", CERT_MANAGER_NAMESPACE, "--ignore-not-found", "-o", "name"]).strip():
        problems.append(f"namespace {CERT_MANAGER_NAMESPACE} exists")
    databases = [item_name(pod) for pod in nvsentinel_pods(lab) if DATABASE_POD.search(item_name(pod))]
    if databases:
        problems.append(f"database pods: {databases}")
    statefulsets = kubectl(lab, ["get", "statefulsets", "-n", NVSENTINEL_NAMESPACE, "-o", "name"]).split()
    if statefulsets:
        problems.append(f"StatefulSets: {statefulsets}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def breaker_status(lab: Lab) -> str:
    # fault-quarantine creates this ConfigMap as CLOSED when it starts, so it exists before the first event.
    found = kubectl(
        lab,
        [
            "get",
            "configmap",
            CIRCUIT_BREAKER_CONFIGMAP,
            "-n",
            NVSENTINEL_NAMESPACE,
            "--ignore-not-found",
            "-o",
            "name",
        ],
    )
    if not found.strip():
        raise CheckFailedError(
            f"ConfigMap {CIRCUIT_BREAKER_CONFIGMAP} does not exist in {NVSENTINEL_NAMESPACE}, "
            "but fault-quarantine creates it when it starts"
        )
    configmap = kubectl_json(lab, ["get", "configmap", CIRCUIT_BREAKER_CONFIGMAP, "-n", NVSENTINEL_NAMESPACE])
    return as_str(field(configmap, "data", "status"), "data.status")


def breaker_metric_agrees(lab: Lab) -> None:
    status = breaker_status(lab)
    states = [
        sample_labels(sample).get("state", "") for sample in metric_query(lab, f"{BREAKER_METRIC} == 1")
    ]
    if states != [status]:
        raise CheckFailedError(
            f"metric {BREAKER_METRIC} is 1 for states {states}, the ConfigMap says {status}"
        )


def check_circuit_breaker(lab: Lab) -> None:
    status = breaker_status(lab)
    if status != CIRCUIT_BREAKER_CLOSED:
        raise CheckFailedError(f"circuit breaker is {status}, expected {CIRCUIT_BREAKER_CLOSED}")
    if namespace_exists(lab, MONITORING_NAMESPACE):
        wait_until_ok(breaker_metric_agrees, lab)


def fault_conditions(node: JsonObject) -> list[str]:
    conditions = as_list(field(node, "status", "conditions"), "status.conditions")
    entries = [as_object(condition, "status.conditions[]") for condition in conditions]
    types = [
        (as_str(entry.get("type"), "status.conditions[].type"), entry.get("status")) for entry in entries
    ]
    return [name for name, status in types if name.startswith(FAULT_CONDITION_PREFIXES) and status == "True"]


def cordoned(node: JsonObject) -> bool:
    return field(node, "spec", "unschedulable") is True


def node_problems(node: JsonObject) -> list[str]:
    name = item_name(node)
    problems: list[str] = []
    if cordoned(node):
        problems.append(f"node {name} is cordoned")
    labels = [label for label in QUARANTINE_LABELS if label in node_labels(node)]
    if labels:
        problems.append(f"node {name} has quarantine labels {labels}")
    conditions = fault_conditions(node)
    if conditions:
        problems.append(f"node {name} has conditions {conditions} True")
    return problems


def open_faults(lab: Lab) -> list[str]:
    problems: list[str] = []
    for node_health in list_items(kubectl_json(lab, ["get", NODE_HEALTH_RESOURCE])):
        checks = as_object(node_health.get("spec"), "nodehealth spec").get("checks")
        if checks:
            names = [
                as_object(entry, "spec.checks[]").get("check") for entry in as_list(checks, "spec.checks")
            ]
            problems.append(f"NodeHealth {item_name(node_health)} has open faults in checks {names}")
    return problems


def check_nothing_wrong(lab: Lab) -> None:
    problems = [problem for node in nodes(lab) for problem in node_problems(node)]
    problems += open_faults(lab)
    if problems:
        raise CheckFailedError("; ".join(problems))


def node_by_name(lab: Lab, name: str) -> JsonObject:
    return kubectl_json(lab, ["get", "node", name])


def dcgm_pods(lab: Lab, worker: str) -> list[JsonObject]:
    pods = list_items(kubectl_json(lab, ["get", "pods", "-n", DCGM_NAMESPACE]))
    return [pod for pod in pods if pod_node(pod) == worker and owner_name(pod) == DCGM_DAEMONSET]


def owner_name(pod: JsonObject) -> str:
    owners = as_list(field(pod, "metadata", "ownerReferences"), "metadata.ownerReferences")
    return as_str(as_object(owners[0], "metadata.ownerReferences[0]").get("name"), "ownerReferences[0].name")


def pod_uid(pod: JsonObject) -> str:
    return as_str(field(pod, "metadata", "uid"), "metadata.uid")


def require_untouched(lab: Lab, worker: str, when: str) -> None:
    node = node_by_name(lab, worker)
    if cordoned(node) or fault_conditions(node):
        raise CheckFailedError(
            f"{when}: node {worker} is cordoned={cordoned(node)}, fault conditions {fault_conditions(node)}"
        )


def replacement_ready(lab: Lab, worker: str, old_uid: str) -> bool:
    return any(pod_uid(pod) != old_uid and pod_ready(pod) for pod in dcgm_pods(lab, worker))


def check_dcgm_restart(lab: Lab) -> None:
    worker = worker_names(lab)[0]
    old = dcgm_pods(lab, worker)
    if len(old) != 1:
        raise CheckFailedError(f"expected one {DCGM_DAEMONSET} pod on {worker}, found {len(old)}")
    kubectl(lab, ["delete", "pod", item_name(old[0]), "-n", DCGM_NAMESPACE, "--wait=true"])
    deadline = time.monotonic() + DCGM_REPLACEMENT_SECONDS
    while not replacement_ready(lab, worker, pod_uid(old[0])):
        require_untouched(lab, worker, "while DCGM restarts")
        if time.monotonic() >= deadline:
            raise CheckFailedError(
                f"no ready replacement for {item_name(old[0])} after {DCGM_REPLACEMENT_SECONDS}s"
            )
        time.sleep(POLL_SECONDS)
    observe_until = time.monotonic() + DCGM_OBSERVE_SECONDS
    while time.monotonic() < observe_until:
        require_untouched(lab, worker, f"after DCGM is ready again, within {DCGM_OBSERVE_SECONDS}s")
        time.sleep(POLL_SECONDS)
    # Without DCGM the exporter's metrics are gone for about 2 minutes and GpuMetricsLost fires, rightly.
    # Leave the cluster as quiet as it was, so that the next check does not see this alert.
    if namespace_exists(lab, MONITORING_NAMESPACE):
        wait_until_ok(check_quiet, lab)


def require_health_module(lab: Lab) -> None:
    if not namespace_exists(lab, NVSENTINEL_NAMESPACE):
        raise HealthModuleOffError("the module health is off in this cluster, so there is nothing to check")


def check_health(lab: Lab) -> bool:
    require_health_module(lab)
    checks: list[Check] = [
        (
            "NVSentinel DaemonSets have the expected pod numbers, Deployments are available, "
            "only per-node agents run on workers",
            check_workloads,
        ),
        ("no cert-manager CRD or namespace and no database pod", check_no_cert_manager_no_database),
        ("circuit breaker CLOSED, and the metric agrees when monitoring is on", check_circuit_breaker),
        (
            "no node cordoned, no quarantine label, no True Gpu*/SysLog* condition, no open fault",
            check_nothing_wrong,
        ),
    ]
    return run_checks(lab, checks)


def check_restart_is_no_fault(lab: Lab) -> bool:
    """Changes the cluster: it deletes one DCGM pod. The other checks only look."""
    require_health_module(lab)
    checks: list[Check] = [
        (
            f"restarting {DCGM_DAEMONSET} on one worker neither cordons it nor sets a Gpu* condition "
            f"within {DCGM_OBSERVE_SECONDS}s, and our alerts are quiet again afterwards",
            check_dcgm_restart,
        )
    ]
    return run_checks(lab, checks)
