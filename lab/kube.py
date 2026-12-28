import json
import os
from dataclasses import dataclass

from lab.cluster import run_kind, tool_env
from lab.command import run_command
from lab.scenario import REPO_ROOT, LabError

JsonObject = dict[str, object]


class NoClusterError(LabError):
    pass


class MultipleClustersError(LabError):
    pass


class UnexpectedJsonError(LabError):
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


def pod_node(pod: JsonObject) -> str:
    return as_str(field(pod, "spec", "nodeName"), "spec.nodeName")
