import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import yaml

from lab.checks_health import (
    CIRCUIT_BREAKER_CONFIGMAP,
    cordoned,
    fault_conditions,
)
from lab.checks_mokka import MOKKA_CONTAINER, MOKKA_NAMESPACE, gpu_listing, mokka_pods
from lab.cluster import NVSENTINEL_NAMESPACE, scenario_config
from lab.kube import (
    JsonObject,
    Lab,
    as_list,
    as_object,
    as_str,
    docker_exec,
    field,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    nodes,
    pod_node,
)
from lab.scenario import LabError

CTL = "nvml-mock-ctl"
KMSG = "/dev/kmsg"
UUID_PLACEHOLDER = "{uuid}"
JOURNALD_MOUNT_DIRECTORY = "/etc/systemd/journald.conf.d/"
FAULT_QUARANTINE = "fault-quarantine"
ROLLOUT_TIMEOUT_SECONDS = 180
BREAKER_COOL_SECONDS = 120
BREAKER_OLD_POD_SECONDS = 120
BREAKER_POLL_SECONDS = 2
# What an operator writes to reset a tripped breaker (spikes.md, circuit breaker).
BREAKER_RESET = {"data": {"status": "CLOSED", "cursor": "RESUME"}}


class CtlCommandError(LabError):
    pass


class NoMokkaPodError(LabError):
    pass


class GpuUuidError(LabError):
    pass


class KernelLogWorkerError(LabError):
    pass


class BreakerResetError(LabError):
    pass


@dataclass(frozen=True)
class Target:
    node: str
    gpu: int


@dataclass(frozen=True)
class Ctl:
    command: str


@dataclass(frozen=True)
class KernelLog:
    line: str


@dataclass(frozen=True)
class Scale:
    namespace: str
    deployment: str
    replicas: int


@dataclass(frozen=True)
class Apply:
    manifest: Path


@dataclass(frozen=True)
class Delete:
    manifest: Path


@dataclass(frozen=True)
class ResetBreaker:
    pass


Step = Ctl | KernelLog | Scale | Apply | Delete | ResetBreaker


def ctl_arguments(command: str, gpu: int) -> list[str]:
    # "temp 142" for GPU 3 becomes: nvml-mock-ctl temp --gpu 3 142
    words = command.split()
    if not words:
        raise CtlCommandError("an empty ctl command cannot be run")
    return [CTL, words[0], "--gpu", str(gpu), *words[1:]]


def mokka_pod(lab: Lab, node: str) -> JsonObject:
    pods = [pod for pod in mokka_pods(lab) if pod_node(pod) == node]
    if len(pods) != 1:
        raise NoMokkaPodError(f"expected one Mokka pod on node {node}, found {[item_name(p) for p in pods]}")
    return pods[0]


def mokka_pod_name(lab: Lab, node: str) -> str:
    return item_name(mokka_pod(lab, node))


def run_ctl(lab: Lab, node: str, gpu: int, command: str) -> str:
    arguments = ["exec", "-n", MOKKA_NAMESPACE, mokka_pod_name(lab, node), "-c", MOKKA_CONTAINER, "--"]
    return kubectl(lab, [*arguments, *ctl_arguments(command, gpu)])


def kernel_log_worker(lab: Lab) -> str:
    # The worker that has the journald file mounted in clusters/<scenario>.yaml reads the kernel log.
    document = as_object(yaml.safe_load(scenario_config(lab.scenario).read_text()), "cluster config")
    workers = [
        as_object(node, "nodes[]")
        for node in as_list(document.get("nodes"), "nodes")
        if as_object(node, "nodes[]").get("role") == "worker"
    ]
    reading = [
        index
        for index, worker in enumerate(workers)
        if any(
            as_str(as_object(mount, "extraMounts[]").get("containerPath"), "containerPath").startswith(
                JOURNALD_MOUNT_DIRECTORY
            )
            for mount in as_list(worker.get("extraMounts", []), "extraMounts")
        )
    ]
    if len(reading) != 1:
        raise KernelLogWorkerError(
            f"expected exactly one worker with a mount in {JOURNALD_MOUNT_DIRECTORY} in "
            f"clusters/{lab.scenario}.yaml, found workers {reading}"
        )
    # kind names the workers <cluster>-worker, <cluster>-worker2, ... in the order of the config.
    suffix = "" if reading[0] == 0 else str(reading[0] + 1)
    name = f"{lab.scenario}-worker{suffix}"
    existing = [item_name(node) for node in nodes(lab)]
    if name not in existing:
        raise KernelLogWorkerError(
            f"worker {name} derived from clusters/{lab.scenario}.yaml is not in {existing}"
        )
    return name


def gpu_uuid(lab: Lab, target: Target) -> str:
    prefix = f"GPU {target.gpu}:"
    lines = [line for line in gpu_listing(lab, mokka_pod(lab, target.node)) if line.startswith(prefix)]
    if len(lines) != 1:
        raise GpuUuidError(
            f"expected one nvidia-smi -L line starting {prefix!r} on {target.node}, got {lines}"
        )
    start = lines[0].find("(UUID: ")
    if start < 0 or not lines[0].endswith(")"):
        raise GpuUuidError(f"no UUID in nvidia-smi line {lines[0]!r}")
    return lines[0][start + len("(UUID: ") : -1]


def write_kernel_log(node: str, line: str) -> None:
    # The line goes to the kernel log of the Docker VM, which all kind nodes share.
    docker_exec(node, ["sh", "-c", f'printf "%s\\n" "$1" > {KMSG}', "sh", line])


def rollout_status(lab: Lab, namespace: str, deployment: str) -> None:
    kubectl(
        lab,
        [
            "rollout",
            "status",
            f"deployment/{deployment}",
            "-n",
            namespace,
            f"--timeout={ROLLOUT_TIMEOUT_SECONDS}s",
        ],
    )


def breaker_pods(lab: Lab) -> list[JsonObject]:
    deployment = kubectl_json(lab, ["get", "deployment", FAULT_QUARANTINE, "-n", NVSENTINEL_NAMESPACE])
    labels = as_object(field(deployment, "spec", "selector", "matchLabels"), "spec.selector.matchLabels")
    selector = ",".join(f"{name}={as_str(value, name)}" for name, value in sorted(labels.items()))
    return list_items(kubectl_json(lab, ["get", "pods", "-n", NVSENTINEL_NAMESPACE, "-l", selector]))


def wait_until(what: str, seconds: int, done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= deadline:
            raise BreakerResetError(f"{what} did not happen within {seconds}s")
        time.sleep(BREAKER_POLL_SECONDS)


def no_fault_condition(lab: Lab) -> bool:
    return not any(fault_conditions(node) for node in nodes(lab))


def old_pod_gone(lab: Lab) -> bool:
    return len(breaker_pods(lab)) == 1


def reset_breaker(lab: Lab, targets: tuple[Target, ...]) -> None:
    # The order is tested (spikes.md): cool, uncordon the healthy nodes, reset, restart. A reset while
    # nodes are still cordoned or hot trips the breaker again.
    for target in targets:
        run_ctl(lab, target.node, target.gpu, "reset")
    wait_until("all Gpu*/SysLog* conditions gone", BREAKER_COOL_SECONDS, partial(no_fault_condition, lab))
    for node in nodes(lab):
        if cordoned(node):
            kubectl(lab, ["uncordon", item_name(node)])
    kubectl(
        lab,
        [
            "patch",
            "configmap",
            CIRCUIT_BREAKER_CONFIGMAP,
            "-n",
            NVSENTINEL_NAMESPACE,
            "--type",
            "merge",
            "-p",
            json.dumps(BREAKER_RESET),
        ],
    )
    kubectl(lab, ["rollout", "restart", f"deployment/{FAULT_QUARANTINE}", "-n", NVSENTINEL_NAMESPACE])
    try:
        rollout_status(lab, NVSENTINEL_NAMESPACE, FAULT_QUARANTINE)
    except LabError as error:
        raise BreakerResetError(
            f"{FAULT_QUARANTINE} did not roll out after the breaker reset: {error}"
        ) from error
    wait_until("the old fault-quarantine pod to be gone", BREAKER_OLD_POD_SECONDS, partial(old_pod_gone, lab))


def run_step(lab: Lab, step: Step, targets: tuple[Target, ...]) -> None:
    match step:
        case Ctl(command=command):
            for target in targets:
                run_ctl(lab, target.node, target.gpu, command)
        case KernelLog(line=line):
            for target in targets:
                write_kernel_log(target.node, line.replace(UUID_PLACEHOLDER, gpu_uuid(lab, target)))
        case Scale(namespace=namespace, deployment=deployment, replicas=replicas):
            kubectl(lab, ["scale", f"deployment/{deployment}", "-n", namespace, f"--replicas={replicas}"])
            if replicas > 0:
                rollout_status(lab, namespace, deployment)
        case Apply(manifest=manifest):
            kubectl(lab, ["apply", "-f", str(manifest)])
        case Delete(manifest=manifest):
            kubectl(lab, ["delete", "-f", str(manifest), "--ignore-not-found", "--wait=true"])
        case ResetBreaker():
            reset_breaker(lab, targets)
