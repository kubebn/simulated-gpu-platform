import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

from lab.cluster import CommandError, run_command, run_kind, tool_env
from lab.scenario import REPO_ROOT, LabError

NAMESPACE = "check-core"
MANIFEST = REPO_ROOT / "manifests" / "check-web.yaml"
WEB_REPLICAS = 3
REQUEST_COUNT = 30
KUBE_PROXY_REPLACEMENT = re.compile(r"^KubeProxyReplacement:\s+True\b", re.MULTILINE)

JsonObject = dict[str, object]


class NoClusterError(LabError):
    pass


class MultipleClustersError(LabError):
    pass


class NamespaceExistsError(LabError):
    pass


class UnexpectedJsonError(LabError):
    pass


class UnknownCheckError(LabError):
    pass


class CheckFailedError(LabError):
    pass


@dataclass(frozen=True)
class Lab:
    scenario: str

    @property
    def context(self) -> str:
        return f"kind-{self.scenario}"

    @property
    def control_plane(self) -> str:
        return f"{self.scenario}-control-plane"


def running_scenarios() -> list[str]:
    scenarios = sorted(path.stem for path in (REPO_ROOT / "clusters").glob("*.yaml"))
    existing = run_kind(["get", "clusters"]).split()
    return [scenario for scenario in scenarios if scenario in existing]


def find_lab() -> Lab:
    running = running_scenarios()
    if not running:
        raise NoClusterError("no lab cluster is running; start one with: mise run up <scenario>")
    if len(running) > 1:
        raise MultipleClustersError(f"more than one lab cluster is running: {running}; keep only one")
    return Lab(running[0])


def kubectl(lab: Lab, args: list[str]) -> str:
    return run_command(["kubectl", "--context", lab.context, *args], tool_env(lab.scenario))


def docker_exec(node: str, args: list[str]) -> str:
    return run_command(["docker", "exec", node, *args], os.environ)


def kubectl_json(lab: Lab, args: list[str]) -> JsonObject:
    text = kubectl(lab, [*args, "-o", "json"])
    document = json.loads(text)
    if not isinstance(document, dict):
        raise UnexpectedJsonError(f"kubectl {' '.join(args)} returned non-object JSON: {text}")
    return document


def as_object(value: object, where: str) -> JsonObject:
    if not isinstance(value, dict):
        raise UnexpectedJsonError(f"{where}: expected an object, got {value!r}")
    return value


def as_list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise UnexpectedJsonError(f"{where}: expected a list, got {value!r}")
    return value


def as_str(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise UnexpectedJsonError(f"{where}: expected a string, got {value!r}")
    return value


def as_int(value: object, where: str) -> int:
    if not isinstance(value, int):
        raise UnexpectedJsonError(f"{where}: expected an integer, got {value!r}")
    return value


def list_items(document: JsonObject) -> list[JsonObject]:
    return [as_object(item, "items[]") for item in as_list(document.get("items"), "items")]


def field(obj: JsonObject, *path: str) -> object:
    value: object = obj
    for key in path:
        value = as_object(value, ".".join(path)).get(key)
    return value


def item_name(item: JsonObject) -> str:
    return as_str(field(item, "metadata", "name"), "metadata.name")


def nodes(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "nodes"]))


def node_names(lab: Lab) -> list[str]:
    return [item_name(node) for node in nodes(lab)]


def node_ready(node: JsonObject) -> bool:
    conditions = as_list(field(node, "status", "conditions"), "status.conditions")
    for condition in conditions:
        entry = as_object(condition, "status.conditions[]")
        if entry.get("type") == "Ready":
            return entry.get("status") == "True"
    return False


def node_internal_ip(node: JsonObject) -> str:
    for address in as_list(field(node, "status", "addresses"), "status.addresses"):
        entry = as_object(address, "status.addresses[]")
        if entry.get("type") == "InternalIP":
            return as_str(entry.get("address"), "status.addresses[].address")
    raise UnexpectedJsonError(f"node {item_name(node)} has no InternalIP")


def web_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", NAMESPACE, "-l", "app=web"]))


def pod_node(pod: JsonObject) -> str:
    return as_str(field(pod, "spec", "nodeName"), "spec.nodeName")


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


def check_dns_and_cluster_ip(lab: Lab) -> None:
    url = f"http://web.{NAMESPACE}.svc.cluster.local/hostname"
    loop = f"while [ $i -lt {REQUEST_COUNT} ]; do curl -sS --max-time 5 {url}; echo; i=$((i+1)); done"
    script = f"set -e; i=0; {loop}"
    output = kubectl(lab, ["exec", "-n", NAMESPACE, "probe", "--", "sh", "-c", script])
    answers = [line.strip() for line in output.splitlines() if line.strip()]
    if len(answers) != REQUEST_COUNT:
        raise CheckFailedError(f"expected {REQUEST_COUNT} answers, got {len(answers)}: {answers}")
    expected = {item_name(pod) for pod in web_pods(lab)}
    if set(answers) != expected:
        raise CheckFailedError(f"answering pods {sorted(set(answers))} differ from {sorted(expected)}")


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
    if len(placement) != WEB_REPLICAS or len(set(placement.values())) != WEB_REPLICAS:
        raise CheckFailedError(f"expected {WEB_REPLICAS} pods on different nodes: {placement}")


CORE_CHECKS: list[tuple[str, Callable[[Lab], None]]] = [
    ("all nodes Ready", check_nodes_ready),
    ("no kube-proxy DaemonSet", check_no_kube_proxy),
    ("no KUBE-SVC iptables rules on any node", check_no_kube_svc_rules),
    ("Cilium KubeProxyReplacement True", check_cilium_replacement),
    (f"DNS and ClusterIP: {REQUEST_COUNT} requests reach all {WEB_REPLICAS} pods", check_dns_and_cluster_ip),
    ("NodePort answers on every node", check_node_port),
    (f"{WEB_REPLICAS} web pods on different nodes", check_pods_spread),
]


def run_checks(lab: Lab, checks: list[tuple[str, Callable[[Lab], None]]]) -> bool:
    passed = True
    for what, check in checks:
        try:
            check(lab)
        except (CheckFailedError, CommandError, UnexpectedJsonError) as error:
            print(f"FAIL {what}: {error}")
            passed = False
        else:
            print(f"ok {what}")
    return passed


def require_no_namespace(lab: Lab) -> None:
    existing = kubectl(lab, ["get", "namespace", NAMESPACE, "--ignore-not-found", "-o", "name"])
    if existing.strip():
        raise NamespaceExistsError(f"namespace {NAMESPACE} already exists; delete it first")


def deploy_workload(lab: Lab) -> None:
    kubectl(lab, ["apply", "-f", str(MANIFEST)])
    kubectl(lab, ["rollout", "status", "deployment/web", "-n", NAMESPACE, "--timeout=180s"])
    kubectl(lab, ["wait", "--for=condition=Ready", "pod/probe", "-n", NAMESPACE, "--timeout=180s"])


def delete_namespace(lab: Lab) -> None:
    kubectl(lab, ["delete", "namespace", NAMESPACE, "--ignore-not-found", "--wait=true", "--timeout=180s"])


def check_core(lab: Lab) -> bool:
    require_no_namespace(lab)
    try:
        deploy_workload(lab)
        return run_checks(lab, CORE_CHECKS)
    finally:
        delete_namespace(lab)


CHECKS: dict[str, Callable[[Lab], bool]] = {"core": check_core}


def run(name: str) -> bool:
    if name not in CHECKS:
        raise UnknownCheckError(f"unknown check {name!r}; known checks: {sorted(CHECKS)}")
    return CHECKS[name](find_lab())
