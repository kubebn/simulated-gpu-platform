import json
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

import yaml

from lab.checking import (
    Check,
    CheckFailedError,
    delete_namespace,
    gpus_per_node,
    require_no_namespace,
    run_checks,
    worker_names,
)
from lab.checks_monitoring import (
    GPU_OPERATOR_NAMESPACE,
    MONITORING_NAMESPACE,
    check_targets,
    curl_get,
    metric_query,
    sample_labels,
    sample_value,
    wait_until_ok,
)
from lab.command import CommandError
from lab.kube import (
    JsonObject,
    Lab,
    UnexpectedJsonError,
    as_list,
    as_object,
    as_str,
    field,
    kubectl,
    kubectl_json,
)
from lab.scenario import REPO_ROOT

NVSENTINEL_NAMESPACE = "nvsentinel"
POLICY_NAMESPACES = (MONITORING_NAMESPACE, GPU_OPERATOR_NAMESPACE, NVSENTINEL_NAMESPACE)
DEFAULT_DENY_POLICY = "default-deny-ingress"
NAMESPACE = "check-netpol"
PROBE_POD = "probe"
# The probe has the image and the security context of the pod in manifests/check-web.yaml.
PROBE_SOURCE = REPO_ROOT / "manifests" / "check-web.yaml"
CONNECT_TIMEOUT = "3s"
# agnhost connect prints one of these words and exits with 1 when the connection does not work.
BLOCKED_OUTPUT = re.compile(r"^(TIMEOUT|REFUSED)$", re.MULTILINE)
DNS_NAMESPACE = "kube-system"
DNS_SERVICE = "kube-dns"
DNS_PORT = 53
EXPORTER_JOB = "monitoring/dcgm-exporter"
EXPORTER_PORT = 9400
NVSENTINEL_JOB = "monitoring/nvsentinel"
NVSENTINEL_METRICS_PORT = 2112
DCGM_SERVICE = "nvidia-dcgm-dra"
DCGM_PORT = 5555
UP_WINDOW = "45s"
# The exporter collects every 5s; a series older than this is not fed by DCGM any more.
FRESH_SECONDS = 45
# Name, Service, port and health path of what runs on the control-plane node, where the lab's checks reach it.
CONTROL_PLANE_SERVICES = (
    ("VictoriaMetrics", "vmsingle-vm", 8428, "/health"),
    ("VictoriaLogs", "vlsingle-vm", 9428, "/health"),
    ("Grafana", "vm-grafana", 80, "/api/health"),
    ("vmalert", "vmalert-vm", 8080, "/health"),
)


def namespace_exists(lab: Lab, namespace: str) -> bool:
    return bool(kubectl(lab, ["get", "namespace", namespace, "--ignore-not-found", "-o", "name"]).strip())


def has_default_deny(lab: Lab, namespace: str) -> None:
    policy = kubectl_json(lab, ["get", "networkpolicy", DEFAULT_DENY_POLICY, "-n", namespace])
    spec = as_object(policy.get("spec"), "spec")
    problems: list[str] = []
    if spec.get("podSelector") != {}:
        problems.append(f"podSelector is {spec.get('podSelector')!r}, not empty")
    if "Ingress" not in as_list(spec.get("policyTypes"), "spec.policyTypes"):
        problems.append(f"policyTypes {spec.get('policyTypes')!r} lack Ingress")
    if spec.get("ingress"):
        problems.append(f"it has ingress rules {spec.get('ingress')!r}")
    if problems:
        raise CheckFailedError(
            f"networkpolicy {DEFAULT_DENY_POLICY} in {namespace} is no default deny: {problems}"
        )


def default_deny_check(namespace: str) -> Check:
    return (
        f"namespace {namespace} has the default-deny ingress policy",
        lambda lab: has_default_deny(lab, namespace),
    )


def probe_manifest() -> JsonObject:
    for document in yaml.safe_load_all(PROBE_SOURCE.read_text()):
        if isinstance(document, dict) and document.get("kind") == "Pod":
            pod = as_object(document, str(PROBE_SOURCE))
            as_object(pod.get("metadata"), "metadata")["namespace"] = NAMESPACE
            return pod
    raise UnexpectedJsonError(f"{PROBE_SOURCE} has no Pod")


def deploy_probe(lab: Lab) -> None:
    kubectl(lab, ["create", "namespace", NAMESPACE])
    with tempfile.TemporaryDirectory() as directory:
        manifest = Path(directory) / "probe.json"
        manifest.write_text(json.dumps(probe_manifest()))
        kubectl(lab, ["create", "-f", str(manifest)])
    kubectl(lab, ["wait", "--for=condition=Ready", f"pod/{PROBE_POD}", "-n", NAMESPACE, "--timeout=180s"])


def probe_connects(lab: Lab, address: str) -> bool:
    command = [
        "exec",
        "-n",
        NAMESPACE,
        PROBE_POD,
        "--",
        "/agnhost",
        "connect",
        f"--timeout={CONNECT_TIMEOUT}",
    ]
    try:
        kubectl(lab, [*command, address])
    except CommandError as error:
        if BLOCKED_OUTPUT.search(str(error)) is None:
            raise
        return False
    return True


def require_connects(lab: Lab, address: str) -> None:
    if not probe_connects(lab, address):
        raise CheckFailedError(f"the probe pod could not connect to {address}")


def require_blocked(lab: Lab, what: str, address: str) -> None:
    if probe_connects(lab, address):
        raise CheckFailedError(f"the probe pod in namespace {NAMESPACE} connected to {what} at {address}")


def cluster_ip(lab: Lab, namespace: str, service: str) -> str:
    document = kubectl_json(lab, ["get", "service", service, "-n", namespace])
    return as_str(field(document, "spec", "clusterIP"), "spec.clusterIP")


def check_probe_reaches_dns(lab: Lab) -> None:
    require_connects(lab, f"{cluster_ip(lab, DNS_NAMESPACE, DNS_SERVICE)}:{DNS_PORT}")


def blocked_control_plane_service(service: str, port: int, path: str) -> Callable[[Lab], None]:
    def check(lab: Lab) -> None:
        address = cluster_ip(lab, MONITORING_NAMESPACE, service)
        # The address is right when the control-plane node, which the lab's own checks use, reaches it.
        curl_get(lab, f"http://{address}:{port}{path}", {})
        require_blocked(lab, service, f"{address}:{port}")

    return check


def scrape_instance(lab: Lab, job: str, port: int) -> str:
    expression = f'last_over_time(up{{job="{job}"}}[{UP_WINDOW}]) == 1'
    instances = sorted(
        labels["instance"]
        for labels in (sample_labels(sample) for sample in metric_query(lab, expression))
        if labels["instance"].endswith(f":{port}")
    )
    if not instances:
        raise CheckFailedError(f"no target of job {job} on port {port} is up, so its address is unproven")
    return instances[0]


def blocked_scrape_target(job: str, port: int) -> Callable[[Lab], None]:
    def check(lab: Lab) -> None:
        # The address is right when vmagent scrapes it successfully.
        require_blocked(lab, job, scrape_instance(lab, job, port))

    return check


def gpu_series_fresh(lab: Lab) -> None:
    expression = (
        "count by (hostname) (max by (hostname, gpu) (timestamp(DCGM_FI_DEV_GPU_TEMP_CELSIUS)) "
        f"> time() - {FRESH_SECONDS})"
    )
    counts = {
        sample_labels(sample)["hostname"]: sample_value(sample) for sample in metric_query(lab, expression)
    }
    expected = {name: float(gpus_per_node(lab)) for name in worker_names(lab)}
    if counts != expected:
        raise CheckFailedError(
            f"GPU series younger than {FRESH_SECONDS}s per hostname {counts}, expected {expected}"
        )


def check_gpu_metrics_fresh(lab: Lab) -> None:
    wait_until_ok(gpu_series_fresh, lab)


def blocked_dcgm_service(lab: Lab) -> None:
    # The exporter reaches DCGM through this Service name, so fresh GPU metrics prove the address.
    wait_until_ok(gpu_series_fresh, lab)
    address = f"{cluster_ip(lab, GPU_OPERATOR_NAMESPACE, DCGM_SERVICE)}:{DCGM_PORT}"
    require_blocked(lab, f"Service {DCGM_SERVICE}", address)


def blocked_checks(lab: Lab) -> list[Check]:
    checks: list[Check] = [
        ("the probe pod reaches the DNS service, so it can connect", check_probe_reaches_dns)
    ]
    for name, service, port, path in CONTROL_PLANE_SERVICES:
        checks.append(
            (
                f"blocked from the probe pod, reachable from the control-plane node: {name} {port}",
                blocked_control_plane_service(service, port, path),
            )
        )
    if namespace_exists(lab, GPU_OPERATOR_NAMESPACE):
        checks.append(
            (
                f"blocked from the probe pod, scraped by vmagent: a dcgm-exporter pod {EXPORTER_PORT}",
                blocked_scrape_target(EXPORTER_JOB, EXPORTER_PORT),
            )
        )
        checks.append(
            (
                f"blocked from the probe pod, used by the exporter: Service {DCGM_SERVICE} {DCGM_PORT}",
                blocked_dcgm_service,
            )
        )
    if namespace_exists(lab, NVSENTINEL_NAMESPACE):
        checks.append(
            (
                f"blocked from the probe pod, scraped by vmagent: NVSentinel {NVSENTINEL_METRICS_PORT}",
                blocked_scrape_target(NVSENTINEL_JOB, NVSENTINEL_METRICS_PORT),
            )
        )
    return checks


def allowed_checks(lab: Lab) -> list[Check]:
    checks: list[Check] = [
        ("allowed: no scrape target is down, vmagent still reaches every target", check_targets)
    ]
    if namespace_exists(lab, GPU_OPERATOR_NAMESPACE):
        checks.append(
            (
                "allowed: GPU metrics are fresh on every worker, the exporter reaches DCGM",
                check_gpu_metrics_fresh,
            )
        )
    return checks


def check_netpol(lab: Lab) -> bool:
    require_no_namespace(lab, NAMESPACE)
    checks = [default_deny_check(name) for name in POLICY_NAMESPACES if namespace_exists(lab, name)]
    if not namespace_exists(lab, MONITORING_NAMESPACE):
        print("blocked and allowed traffic skipped: monitoring is off, nothing can show what is reached")
        return run_checks(lab, checks)
    try:
        deploy_probe(lab)
        return run_checks(lab, [*checks, *blocked_checks(lab), *allowed_checks(lab)])
    finally:
        delete_namespace(lab, NAMESPACE)
