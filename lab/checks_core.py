import re
import time

from lab.checking import (
    Check,
    CheckFailedError,
    delete_namespace,
    require_no_namespace,
    run_checks,
)
from lab.cluster import worker_count
from lab.command import CommandError
from lab.kube import (
    JsonObject,
    Lab,
    as_int,
    as_list,
    as_object,
    docker_exec,
    field,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    node_internal_ip,
    node_names,
    node_ready,
    nodes,
    pod_node,
)
from lab.scenario import REPO_ROOT

NAMESPACE = "check-core"
MANIFEST = REPO_ROOT / "manifests" / "check-web.yaml"
REQUEST_COUNT = 30
SERVICE_CONVERGENCE_SECONDS = 10
KUBE_PROXY_REPLACEMENT = re.compile(r"^KubeProxyReplacement:\s+True\b", re.MULTILINE)


def web_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", NAMESPACE, "-l", "app=web"]))


def web_node_port(lab: Lab) -> int:
    service = kubectl_json(lab, ["get", "service", "web", "-n", NAMESPACE])
    ports = as_list(field(service, "spec", "ports"), "spec.ports")
    return as_int(as_object(ports[0], "spec.ports[0]").get("nodePort"), "spec.ports[0].nodePort")


def check_nodes_ready(lab: Lab) -> None:
    not_ready = [item_name(node) for node in nodes(lab) if not node_ready(node)]
    if not_ready:
        raise CheckFailedError(f"nodes not Ready: {not_ready}")


def check_no_kube_proxy(lab: Lab) -> None:
    daemonsets = list_items(kubectl_json(lab, ["get", "daemonsets", "-n", "kube-system"]))
    found = [item_name(item) for item in daemonsets if item_name(item) == "kube-proxy"]
    if found:
        raise CheckFailedError("DaemonSet kube-proxy exists in kube-system")


def check_no_kube_svc_rules(lab: Lab) -> None:
    problems: list[str] = []
    for node in node_names(lab):
        try:
            rules = docker_exec(node, ["iptables-save"])
        except CommandError as error:
            problems.append(f"{node}: iptables-save failed: {error}")
            continue
        count = sum(1 for line in rules.splitlines() if "KUBE-SVC" in line)
        if count:
            problems.append(f"{node}: {count} KUBE-SVC lines")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_cilium_replacement(lab: Lab) -> None:
    status = kubectl(
        lab,
        ["exec", "-n", "kube-system", "ds/cilium", "-c", "cilium-agent", "--", "cilium-dbg", "status"],
    )
    if KUBE_PROXY_REPLACEMENT.search(status) is None:
        raise CheckFailedError(f"KubeProxyReplacement is not True; cilium-dbg status:\n{status}")


def service_answers(lab: Lab) -> set[str]:
    url = f"http://web.{NAMESPACE}.svc.cluster.local/hostname"
    loop = f"while [ $i -lt {REQUEST_COUNT} ]; do curl -sS --max-time 5 {url}; echo; i=$((i+1)); done"
    script = f"set -e; i=0; {loop}"
    output = kubectl(lab, ["exec", "-n", NAMESPACE, "probe", "--", "sh", "-c", script])
    answers = [line.strip() for line in output.splitlines() if line.strip()]
    if len(answers) != REQUEST_COUNT:
        raise CheckFailedError(f"expected {REQUEST_COUNT} answers, got {len(answers)}: {answers}")
    return set(answers)


def check_dns_and_cluster_ip(lab: Lab) -> None:
    expected = {item_name(pod) for pod in web_pods(lab)}
    # A pod is Ready up to about a second before every node routes to it, so allow time for all pods
    # to answer. No request may fail, not even during that time.
    deadline = time.monotonic() + SERVICE_CONVERGENCE_SECONDS
    answers = service_answers(lab)
    while answers != expected and time.monotonic() < deadline:
        answers = service_answers(lab)
    if answers != expected:
        raise CheckFailedError(
            f"after {SERVICE_CONVERGENCE_SECONDS}s, answering pods {sorted(answers)} "
            f"differ from {sorted(expected)}"
        )


def check_node_port(lab: Lab) -> None:
    port = web_node_port(lab)
    problems: list[str] = []
    for node in nodes(lab):
        address = node_internal_ip(node)
        try:
            answer = docker_exec(
                lab.control_plane,
                ["curl", "-sS", "--max-time", "5", f"http://{address}:{port}/hostname"],
            )
        except CommandError as error:
            problems.append(f"{item_name(node)} ({address}:{port}): {error}")
            continue
        if not answer.strip():
            problems.append(f"{item_name(node)} ({address}:{port}): empty answer")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_pods_spread(lab: Lab) -> None:
    placement = {item_name(pod): pod_node(pod) for pod in web_pods(lab)}
    workers = worker_count(lab.scenario)
    if len(placement) != workers or len(set(placement.values())) != workers:
        raise CheckFailedError(f"expected {workers} pods on different nodes: {placement}")


def deploy_workload(lab: Lab) -> None:
    kubectl(lab, ["apply", "-f", str(MANIFEST)])
    # One pod per worker, so that every worker is tested; the pods spread over different nodes.
    kubectl(lab, ["scale", "deployment/web", "-n", NAMESPACE, f"--replicas={worker_count(lab.scenario)}"])
    kubectl(lab, ["rollout", "status", "deployment/web", "-n", NAMESPACE, "--timeout=180s"])
    kubectl(lab, ["wait", "--for=condition=Ready", "pod/probe", "-n", NAMESPACE, "--timeout=180s"])


def core_checks(lab: Lab) -> list[Check]:
    workers = worker_count(lab.scenario)
    return [
        ("all nodes Ready", check_nodes_ready),
        ("no kube-proxy DaemonSet", check_no_kube_proxy),
        ("no KUBE-SVC iptables rules on any node", check_no_kube_svc_rules),
        ("Cilium KubeProxyReplacement True", check_cilium_replacement),
        (f"DNS and ClusterIP: {REQUEST_COUNT} requests reach all {workers} pods", check_dns_and_cluster_ip),
        ("NodePort answers on every node", check_node_port),
        (f"{workers} web pods on different nodes", check_pods_spread),
    ]


def check_core(lab: Lab) -> bool:
    require_no_namespace(lab, NAMESPACE)
    try:
        deploy_workload(lab)
        return run_checks(lab, core_checks(lab))
    finally:
        delete_namespace(lab, NAMESPACE)
