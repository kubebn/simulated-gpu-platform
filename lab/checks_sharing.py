"""`mise run check sharing`: GPUs shared through the NVIDIA device plugin, as MIG slices or as whole GPUs.

The variant is read from the running cluster (the arguments of the device plugin), so it does not matter how
`up sharing` was started.
"""

import time
from collections.abc import Callable
from typing import Literal

from lab.checking import (
    Check,
    CheckFailedError,
    delete_namespace,
    gpus_per_node,
    require_module_on,
    require_no_namespace,
    run_checks,
    scenario_modules,
    unschedulable_message,
    worker_names,
)
from lab.checks_mokka import gpu_listing, mokka_pods
from lab.cluster import (
    DEVICE_PLUGIN_DAEMONSET,
    DEVICE_PLUGIN_NAMESPACE,
    MOKKA_CONTAINER,
    MOKKA_NAMESPACE,
    mig_layout,
    worker_count,
)
from lab.command import CommandError
from lab.inject import run_ctl
from lab.kube import (
    JsonObject,
    Lab,
    as_list,
    as_object,
    as_str,
    field,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    nodes,
)
from lab.scenario import REPO_ROOT

SHARING_NAMESPACE = "check-sharing"
SHARING_MANIFEST = REPO_ROOT / "manifests" / "check-slices.yaml"
GPU_RESOURCE = "nvidia.com/gpu"
MIG_STRATEGY_PREFIX = "--mig-strategy="
MIG_STRATEGY_SLICES = "single"
MIG_STRATEGY_WHOLE = "none"
MIG_UUID_PREFIX = "MIG-"
SLICE_POD_SELECTOR = "app=slices"
POD_WAIT_SECONDS = 180
SETTLE_SECONDS = 15
MEMORY_WAIT_SECONDS = 60
POLL_SECONDS = 2
LOST_WAIT_SECONDS = 60
PLUGIN_RESTART_SECONDS = 120
# No --xid: the plugin reacts to the lost GPU itself, so nothing has to reach the shared kernel log.
LOST_INJECT = "fail --mode lost"
LOST_HEAL = "fail --mode healthy"
LOST_GPU = 0
# The GPU the run-time MIG change is made on.
MIG_GPU = 0

Variant = Literal["mig", "whole"]


def installed_variant(lab: Lab) -> Variant:
    daemonset = kubectl_json(
        lab, ["get", "daemonset", DEVICE_PLUGIN_DAEMONSET, "-n", DEVICE_PLUGIN_NAMESPACE]
    )
    containers = as_list(
        field(daemonset, "spec", "template", "spec", "containers"), "spec.template.spec.containers"
    )
    args = [
        as_str(arg, "args[]")
        for container in containers
        for arg in as_list(as_object(container, "containers[]").get("args"), "containers[].args")
    ]
    strategies = [
        arg.removeprefix(MIG_STRATEGY_PREFIX) for arg in args if arg.startswith(MIG_STRATEGY_PREFIX)
    ]
    if strategies == [MIG_STRATEGY_SLICES]:
        return "mig"
    if strategies == [MIG_STRATEGY_WHOLE]:
        return "whole"
    raise CheckFailedError(
        f"DaemonSet {DEVICE_PLUGIN_NAMESPACE}/{DEVICE_PLUGIN_DAEMONSET} has {MIG_STRATEGY_PREFIX} values "
        f"{strategies}, expected one of {MIG_STRATEGY_SLICES!r} or {MIG_STRATEGY_WHOLE!r}"
    )


def allocatable_gpus(lab: Lab, node: str) -> str | None:
    for item in nodes(lab):
        if item_name(item) == node:
            allocatable = as_object(field(item, "status", "allocatable"), "status.allocatable")
            value = allocatable.get(GPU_RESOURCE)
            return None if value is None else as_str(value, f"allocatable {GPU_RESOURCE}")
    raise CheckFailedError(f"node {node} does not exist")


def poll_until(what: str, seconds: int, done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= deadline:
            raise CheckFailedError(f"{what} did not happen within {seconds}s")
        time.sleep(POLL_SECONDS)


def check_allocatable(expected_per_node: int) -> Callable[[Lab], None]:
    def check(lab: Lab) -> None:
        wrong = {
            node: allocatable_gpus(lab, node)
            for node in worker_names(lab)
            if allocatable_gpus(lab, node) != str(expected_per_node)
        }
        if wrong:
            raise CheckFailedError(
                f"allocatable {GPU_RESOURCE} per worker {wrong}, expected {expected_per_node}"
            )

    return check


def slice_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", SHARING_NAMESPACE, "-l", SLICE_POD_SELECTOR]))


def scale_slices(lab: Lab, replicas: int) -> None:
    kubectl(lab, ["scale", "deployment/slices", "-n", SHARING_NAMESPACE, f"--replicas={replicas}"])


def wait_for_ready_replicas(lab: Lab, replicas: int) -> None:
    try:
        kubectl(
            lab,
            [
                "wait",
                "deployment/slices",
                "-n",
                SHARING_NAMESPACE,
                f"--for=jsonpath={{.status.readyReplicas}}={replicas}",
                f"--timeout={POD_WAIT_SECONDS}s",
            ],
        )
    except CommandError as error:
        pods = slice_pods(lab)
        phases = sorted(as_str(field(pod, "status", "phase"), "status.phase") for pod in pods)
        raise CheckFailedError(
            f"{replicas} pods did not get a GPU within {POD_WAIT_SECONDS}s: pod phases {phases}; {error}"
        ) from error


def phase_of(pod: JsonObject) -> str:
    return as_str(field(pod, "status", "phase"), "status.phase")


def total_gpus(lab: Lab, per_node: int) -> int:
    return worker_count(lab.scenario) * per_node


def check_slices_in_use_and_surplus_pending(lab: Lab) -> None:
    gpus = total_gpus(lab, gpus_per_node(lab) * mig_layout().slices_per_gpu)
    wait_for_ready_replicas(lab, gpus)
    pods = slice_pods(lab)
    running = [pod for pod in pods if phase_of(pod) == "Running"]
    others = [pod for pod in pods if phase_of(pod) != "Running"]
    not_unschedulable = [item_name(pod) for pod in others if unschedulable_message(pod) is None]
    if len(running) != gpus or len(others) != 1 or not_unschedulable:
        raise CheckFailedError(
            f"expected {gpus} Running and 1 Unschedulable, got {len(running)} Running and "
            f"{len(others)} others; "
            f"others not Unschedulable: {not_unschedulable}"
        )


def visible_devices(lab: Lab, pod: JsonObject) -> str:
    return kubectl(
        lab, ["exec", "-n", SHARING_NAMESPACE, item_name(pod), "--", "printenv", "NVIDIA_VISIBLE_DEVICES"]
    ).strip()


def check_every_pod_has_its_own_slice(lab: Lab) -> None:
    running = [pod for pod in slice_pods(lab) if phase_of(pod) == "Running"]
    devices = {item_name(pod): visible_devices(lab, pod) for pod in running}
    not_slices = {pod: device for pod, device in devices.items() if not device.startswith(MIG_UUID_PREFIX)}
    if not_slices:
        raise CheckFailedError(
            f"NVIDIA_VISIBLE_DEVICES is not a MIG slice ({MIG_UUID_PREFIX}...) in {not_slices}"
        )
    if len(set(devices.values())) != len(running):
        raise CheckFailedError(
            f"{len(running)} Running pods got only {len(set(devices.values()))} different slices"
        )


def mig_lines(lab: Lab) -> list[str]:
    lines = [line for pod in mokka_pods(lab) for line in gpu_listing(lab, pod)]
    return sorted(line for line in lines if MIG_UUID_PREFIX in line)


def smi_mig(lab: Lab, args: list[str]) -> None:
    pod = item_name(mokka_pods(lab)[0])
    kubectl(
        lab, ["exec", "-n", MOKKA_NAMESPACE, pod, "-c", MOKKA_CONTAINER, "--", "nvidia-smi", "mig", *args]
    )


def check_runtime_slice_is_visible_but_not_allocatable(lab: Lab) -> None:
    profile = mig_layout().profile
    per_node = gpus_per_node(lab) * mig_layout().slices_per_gpu
    before = mig_lines(lab)
    try:
        # The boards are full, so GPU 0 is emptied first (every compute instance, then every GPU instance,
        # the order NVML demands), and one slice is made in its place.
        smi_mig(lab, ["-i", str(MIG_GPU), "-dci"])
        smi_mig(lab, ["-i", str(MIG_GPU), "-dgi"])
        smi_mig(lab, ["-i", str(MIG_GPU), "-cgi", profile, "-C"])
        after = mig_lines(lab)
        if after == before:
            raise CheckFailedError(f"nvidia-smi -L lists the same {len(before)} MIG devices after the change")
        print(f"  nvidia-smi -L: {len(before)} MIG devices before the run-time change, {len(after)} after")
        # The pods still hold their slices, and the one that was Pending still has nothing to wait for.
        time.sleep(SETTLE_SECONDS)
        check_allocatable(per_node)(lab)
        check_slices_in_use_and_surplus_pending(lab)
    finally:
        # Clears the run-time layout: NVML returns to the one installed.
        reset_overrides(lab)


def reset_overrides(lab: Lab) -> None:
    # Nothing else is injected in this scenario, so clearing every override on the node is safe.
    for pod in mokka_pods(lab):
        kubectl(
            lab,
            [
                "exec",
                "-n",
                MOKKA_NAMESPACE,
                item_name(pod),
                "-c",
                MOKKA_CONTAINER,
                "--",
                "nvml-mock-ctl",
                "reset",
            ],
        )


def memory_used(lab: Lab) -> list[int]:
    pod = item_name(mokka_pods(lab)[0])
    output = kubectl(
        lab,
        [
            "exec",
            "-n",
            MOKKA_NAMESPACE,
            pod,
            "-c",
            MOKKA_CONTAINER,
            "--",
            "nvidia-smi",
            "--query-gpu=memory.used",
            "--format=csv,noheader,nounits",
        ],
    )
    values = output.split()
    if not all(value.isdigit() for value in values):
        raise CheckFailedError(f"nvidia-smi --query-gpu=memory.used printed {output!r}, expected numbers")
    return [int(value) for value in values]


def check_memory_follows_allocation(lab: Lab) -> None:
    gpus = gpus_per_node(lab)
    idle = memory_used(lab)
    if idle != [0] * gpus:
        raise CheckFailedError(f"used memory before any pod is {idle} MiB, expected {gpus} zeros")
    scale_slices(lab, 1)
    wait_for_ready_replicas(lab, 1)
    try:
        poll_until("used memory to rise on exactly one GPU", MEMORY_WAIT_SECONDS, lambda: busy_gpus(lab) == 1)
        print(f"  used memory with one pod: {memory_used(lab)} MiB")
    finally:
        scale_slices(lab, 0)
    poll_until("used memory to return to 0", MEMORY_WAIT_SECONDS, lambda: memory_used(lab) == [0] * gpus)


def busy_gpus(lab: Lab) -> int:
    return sum(1 for used in memory_used(lab) if used > 0)


def restart_device_plugin(lab: Lab) -> None:
    daemonset = f"daemonset/{DEVICE_PLUGIN_DAEMONSET}"
    kubectl(lab, ["rollout", "restart", daemonset, "-n", DEVICE_PLUGIN_NAMESPACE])
    kubectl(
        lab,
        [
            "rollout",
            "status",
            daemonset,
            "-n",
            DEVICE_PLUGIN_NAMESPACE,
            f"--timeout={PLUGIN_RESTART_SECONDS}s",
        ],
    )


def check_lost_gpu_blocks_node_until_plugin_restart(expected_per_node: int) -> Callable[[Lab], None]:
    # Measured on v0.18.2: one lost GPU makes the plugin mark every GPU of the node unhealthy, and it never
    # marks them healthy again. An Xid 48 alone changes nothing (spikes.md, 4b).
    def check(lab: Lab) -> None:
        worker = worker_names(lab)[0]
        try:
            run_ctl(lab, worker, LOST_GPU, LOST_INJECT)
            try:
                poll_until(
                    f"allocatable {GPU_RESOURCE} of {worker} to fall to 0",
                    LOST_WAIT_SECONDS,
                    lambda: allocatable_gpus(lab, worker) == "0",
                )
            finally:
                run_ctl(lab, worker, LOST_GPU, LOST_HEAL)
            time.sleep(SETTLE_SECONDS)
            healed = allocatable_gpus(lab, worker)
            if healed != "0":
                raise CheckFailedError(
                    f"allocatable {GPU_RESOURCE} of {worker} is {healed} after the GPU healed, expected 0 "
                    "until the device plugin restarts"
                )
        finally:
            restart_device_plugin(lab)
        poll_until(
            f"allocatable {GPU_RESOURCE} of {worker} to return to {expected_per_node}",
            LOST_WAIT_SECONDS,
            lambda: allocatable_gpus(lab, worker) == str(expected_per_node),
        )

    return check


def lost_gpu_check(expected_per_node: int) -> Check:
    return (
        f"one lost GPU takes allocatable from {expected_per_node} to 0, "
        "and it returns only when the device plugin restarts",
        check_lost_gpu_blocks_node_until_plugin_restart(expected_per_node),
    )


def deploy_slices(lab: Lab) -> None:
    kubectl(lab, ["apply", "-f", str(SHARING_MANIFEST)])


def mig_checks(lab: Lab) -> list[Check]:
    layout = mig_layout()
    per_node = gpus_per_node(lab) * layout.slices_per_gpu
    return [
        (
            f"every worker advertises {per_node} {GPU_RESOURCE} ({gpus_per_node(lab)} GPUs of "
            f"{layout.slices_per_gpu} {layout.profile} slices)",
            check_allocatable(per_node),
        ),
        (
            "every slice is used by a Running pod, the next pod is Pending and Unschedulable",
            check_slices_in_use_and_surplus_pending,
        ),
        ("every Running pod got a different MIG slice", check_every_pod_has_its_own_slice),
        (
            f"a {layout.profile} slice made at run time with nvidia-smi mig is visible, "
            f"but allocatable stays "
            f"{per_node} and the Pending pod stays Pending",
            check_runtime_slice_is_visible_but_not_allocatable,
        ),
        lost_gpu_check(per_node),
    ]


def whole_checks(lab: Lab) -> list[Check]:
    return [
        (
            f"every worker advertises {gpus_per_node(lab)} {GPU_RESOURCE}",
            check_allocatable(gpus_per_node(lab)),
        ),
        (
            "used memory rises on one GPU when a pod gets it, and returns to 0 when the pod is gone",
            check_memory_follows_allocation,
        ),
        lost_gpu_check(gpus_per_node(lab)),
    ]


def check_mig(lab: Lab) -> bool:
    deploy_slices(lab)
    scale_slices(lab, total_gpus(lab, gpus_per_node(lab) * mig_layout().slices_per_gpu) + 1)
    return run_checks(lab, mig_checks(lab))


def check_whole(lab: Lab) -> bool:
    deploy_slices(lab)
    return run_checks(lab, whole_checks(lab))


def check_sharing(lab: Lab) -> bool:
    require_module_on(lab, "sharing", "gpuPlugin", scenario_modules(lab).gpuPlugin)
    require_no_namespace(lab, SHARING_NAMESPACE)
    variant = installed_variant(lab)
    print(f"variant: {'MIG slices' if variant == 'mig' else 'whole GPUs with allocation-aware memory'}")
    try:
        return check_mig(lab) if variant == "mig" else check_whole(lab)
    finally:
        delete_namespace(lab, SHARING_NAMESPACE)
