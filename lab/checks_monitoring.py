import json
import time
from collections.abc import Callable

from lab.checking import (
    Check,
    CheckFailedError,
    gpus_per_node,
    run_checks,
    worker_names,
)
from lab.command import CommandError
from lab.kube import (
    JsonObject,
    Lab,
    UnexpectedJsonError,
    as_list,
    as_object,
    as_str,
    docker_exec,
    field,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    node_names,
    pod_node,
)

MONITORING_NAMESPACE = "monitoring"
GPU_OPERATOR_NAMESPACE = "gpu-operator"
VMSINGLE_SERVICE = "vmsingle-vm"
VMSINGLE_PORT = 8428
VLSINGLE_SERVICE = "vlsingle-vm"
VLSINGLE_PORT = 9428
CURL_SECONDS = 30
DATA_WAIT_SECONDS = 180
POLL_SECONDS = 5
# VictoriaMetrics returns the last sample of a series for 5 minutes, also when its target is gone.
# Three scrape intervals (15s each) tell a live target from a gone one.
UP_WINDOW = "45s"
SCRAPED_JOBS = ("kubelet", "node-exporter", "kube-state-metrics")
LOG_NAMESPACE_FIELD = "kubernetes.pod_namespace"
MOKKA_NAMESPACE = "mokka"
AGENT_POD_LABEL = "app.kubernetes.io/name"
AGENT_POD_NAMES = ("prometheus-node-exporter", "vlagent")


def service_url(lab: Lab, service: str, port: int) -> str:
    document = kubectl_json(lab, ["get", "service", service, "-n", MONITORING_NAMESPACE])
    address = as_str(field(document, "spec", "clusterIP"), "spec.clusterIP")
    return f"http://{address}:{port}"


def curl_get(lab: Lab, url: str, parameters: dict[str, str]) -> str:
    query = [arg for name, value in parameters.items() for arg in ("--data-urlencode", f"{name}={value}")]
    command = ["curl", "-sS", "--fail-with-body", "--max-time", str(CURL_SECONDS), "-G", *query, url]
    return docker_exec(lab.control_plane, command)


def metric_query(lab: Lab, expression: str) -> list[JsonObject]:
    url = f"{service_url(lab, VMSINGLE_SERVICE, VMSINGLE_PORT)}/api/v1/query"
    text = curl_get(lab, url, {"query": expression})
    document = json.loads(text)
    if as_object(document, "query response").get("status") != "success":
        raise UnexpectedJsonError(f"query {expression!r} did not succeed: {text}")
    result = as_list(field(as_object(document, "query response"), "data", "result"), "data.result")
    return [as_object(sample, "data.result[]") for sample in result]


def sample_labels(sample: JsonObject) -> dict[str, str]:
    metric = as_object(sample.get("metric"), "data.result[].metric")
    return {name: as_str(value, f"metric.{name}") for name, value in metric.items()}


def sample_value(sample: JsonObject) -> float:
    pair = as_list(sample.get("value"), "data.result[].value")
    return float(as_str(pair[1], "data.result[].value[1]"))


def log_lines(lab: Lab, expression: str) -> list[str]:
    url = f"{service_url(lab, VLSINGLE_SERVICE, VLSINGLE_PORT)}/select/logsql/query"
    text = curl_get(lab, url, {"query": expression, "limit": "1"})
    return [line for line in text.splitlines() if line.strip()]


def wait_until_ok(check: Callable[[Lab], None], lab: Lab) -> None:
    deadline = time.monotonic() + DATA_WAIT_SECONDS
    while True:
        try:
            check(lab)
        except (CheckFailedError, CommandError) as error:
            if time.monotonic() >= deadline:
                raise CheckFailedError(f"still failing after {DATA_WAIT_SECONDS}s: {error}") from error
            time.sleep(POLL_SECONDS)
        else:
            return


def gpu_operator_installed(lab: Lab) -> bool:
    found = kubectl(lab, ["get", "namespace", GPU_OPERATOR_NAMESPACE, "--ignore-not-found", "-o", "name"])
    return bool(found.strip())


def targets_up(lab: Lab) -> None:
    down = [sample_labels(sample) for sample in metric_query(lab, f"last_over_time(up[{UP_WINDOW}]) == 0")]
    if down:
        raise CheckFailedError(f"scrape targets that are down: {down}")
    problems = [
        f"no target for job {job}"
        for job in SCRAPED_JOBS
        if not metric_query(lab, f'count(last_over_time(up{{job="{job}"}}[{UP_WINDOW}]))')
    ]
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_targets(lab: Lab) -> None:
    wait_until_ok(targets_up, lab)


def gpus_per_worker(lab: Lab) -> None:
    expression = "count by (hostname) (max by (hostname, gpu) (DCGM_FI_DEV_GPU_TEMP_CELSIUS))"
    counts = {
        sample_labels(sample)["hostname"]: sample_value(sample) for sample in metric_query(lab, expression)
    }
    expected = {name: float(gpus_per_node(lab)) for name in worker_names(lab)}
    if counts != expected:
        raise CheckFailedError(f"GPUs per hostname {counts}, expected {expected}")


def check_gpus(lab: Lab) -> None:
    wait_until_ok(gpus_per_worker, lab)


def check_gpus_skipped(lab: Lab) -> None:
    return None


def logs_arrived(lab: Lab) -> None:
    namespaces = ["kube-system", MONITORING_NAMESPACE]
    if gpu_operator_installed(lab):
        namespaces.append(GPU_OPERATOR_NAMESPACE)
    missing = [name for name in namespaces if not log_lines(lab, f"{LOG_NAMESPACE_FIELD}:={name}")]
    if missing:
        raise CheckFailedError(f"no log lines from namespaces {missing}")


def check_logs(lab: Lab) -> None:
    wait_until_ok(logs_arrived, lab)


def check_no_dropped_rows(lab: Lab) -> None:
    samples = metric_query(lab, "sum(increase(vm_rows_ignored_total[5m]))")
    dropped = [sample_value(sample) for sample in samples if sample_value(sample) != 0]
    if dropped:
        raise CheckFailedError(f"VictoriaMetrics ignored rows in the last 5 minutes: {dropped}")


def check_no_mokka_data(lab: Lab) -> None:
    series = metric_query(lab, f'count({{namespace="{MOKKA_NAMESPACE}"}})')
    if series:
        raise CheckFailedError(f"metric series with namespace={MOKKA_NAMESPACE} exist: {series}")
    lines = log_lines(lab, f"{LOG_NAMESPACE_FIELD}:={MOKKA_NAMESPACE}")
    if lines:
        raise CheckFailedError(f"log lines from namespace {MOKKA_NAMESPACE} exist: {lines}")


def memory_by_node(lab: Lab) -> None:
    expression = "count by (node) (container_memory_working_set_bytes)"
    seen = {sample_labels(sample).get("node", "") for sample in metric_query(lab, expression)}
    missing = sorted(set(node_names(lab)) - seen)
    if missing:
        raise CheckFailedError(f"no container_memory_working_set_bytes for nodes {missing}")


def check_kubelet_series(lab: Lab) -> None:
    wait_until_ok(memory_by_node, lab)


def check_agents_only_on_workers(lab: Lab) -> None:
    workers = set(worker_names(lab))
    pods = list_items(kubectl_json(lab, ["get", "pods", "-n", MONITORING_NAMESPACE]))
    misplaced = [
        f"{item_name(pod)} on {pod_node(pod)}"
        for pod in pods
        if pod_node(pod) in workers and not is_agent(pod)
    ]
    if misplaced:
        raise CheckFailedError(f"monitoring pods on worker nodes: {misplaced}")


def is_agent(pod: JsonObject) -> bool:
    labels = as_object(field(pod, "metadata", "labels"), "metadata.labels")
    return labels.get(AGENT_POD_LABEL) in AGENT_POD_NAMES


def check_monitoring(lab: Lab) -> bool:
    gpu_check: Check
    if gpu_operator_installed(lab):
        gpu_check = (f"{gpus_per_node(lab)} GPUs per worker in the DCGM metrics", check_gpus)
    else:
        gpu_check = ("GPUs per worker in the DCGM metrics skipped: gpuDra is off", check_gpus_skipped)
    checks: list[Check] = [
        (
            "no scrape target is down; kubelet, node-exporter and kube-state-metrics have targets",
            check_targets,
        ),
        gpu_check,
        ("logs arrived from kube-system, monitoring and, when on, gpu-operator", check_logs),
        ("VictoriaMetrics drops no rows", check_no_dropped_rows),
        (f"no metric series and no log line from namespace {MOKKA_NAMESPACE}", check_no_mokka_data),
        ("container_memory_working_set_bytes exists for every node", check_kubelet_series),
        ("only node-exporter and vlagent run on worker nodes", check_agents_only_on_workers),
    ]
    return run_checks(lab, checks)
