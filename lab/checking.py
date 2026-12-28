import re
from collections.abc import Callable

from lab.command import CommandError
from lab.kube import (
    JsonObject,
    Lab,
    UnexpectedJsonError,
    as_list,
    as_object,
    field,
    item_name,
    kubectl,
    nodes,
)
from lab.scenario import LabError

CONTROL_PLANE_LABEL = "node-role.kubernetes.io/control-plane"
GPUS_PER_NODE = 8
GPU_UUID = re.compile(r"\(UUID: (GPU-[0-9a-fA-F-]+)\)")


class CheckFailedError(LabError):
    pass


class NamespaceExistsError(LabError):
    pass


class ClusterConfigError(LabError):
    pass


Check = tuple[str, Callable[[Lab], None]]


def pod_ready(pod: JsonObject) -> bool:
    conditions = as_list(field(pod, "status", "conditions"), "status.conditions")
    for condition in conditions:
        entry = as_object(condition, "status.conditions[]")
        if entry.get("type") == "Ready":
            return entry.get("status") == "True"
    return False


def node_labels(node: JsonObject) -> JsonObject:
    return as_object(field(node, "metadata", "labels"), "metadata.labels")


def worker_names(lab: Lab) -> list[str]:
    return sorted(item_name(node) for node in nodes(lab) if CONTROL_PLANE_LABEL not in node_labels(node))


def run_checks(lab: Lab, checks: list[Check]) -> bool:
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


def require_no_namespace(lab: Lab, namespace: str) -> None:
    existing = kubectl(lab, ["get", "namespace", namespace, "--ignore-not-found", "-o", "name"])
    if existing.strip():
        raise NamespaceExistsError(f"namespace {namespace} already exists; delete it first")


def delete_namespace(lab: Lab, namespace: str) -> None:
    kubectl(lab, ["delete", "namespace", namespace, "--ignore-not-found", "--wait=true", "--timeout=180s"])
