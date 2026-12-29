from lab.checking import (
    CONTROL_PLANE_LABEL,
    GPU_UUID,
    Check,
    CheckFailedError,
    gpus_per_node,
    node_labels,
    pod_ready,
    run_checks,
)
from lab.cluster import MOKKA_CONTAINER, MOKKA_NAMESPACE, MOKKA_SELECTOR, worker_count
from lab.kube import (
    JsonObject,
    Lab,
    UnexpectedJsonError,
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
from lab.scenario import load_scenario

MOKKA_KMSG_ENV = "MOCK_NVML_KMSG"
GPU_POOL_LABEL = "gpu-pool"


def mokka_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", MOKKA_NAMESPACE, "-l", MOKKA_SELECTOR]))


def gpu_model(lab: Lab) -> str:
    # nvidia-smi names the board after the profile, for example "NVIDIA H100 80GB HBM3".
    return load_scenario(lab.scenario).profile.upper()


def gpu_listing(lab: Lab, pod: JsonObject) -> list[str]:
    output = kubectl(
        lab,
        ["exec", "-n", MOKKA_NAMESPACE, item_name(pod), "-c", MOKKA_CONTAINER, "--", "nvidia-smi", "-L"],
    )
    return [line for line in output.splitlines() if line.strip()]


def board_lines(lab: Lab, pod: JsonObject) -> list[str]:
    # With MIG, the lines of the slices follow their board, indented.
    return [line for line in gpu_listing(lab, pod) if line.startswith("GPU ")]


def check_mokka_pods(lab: Lab) -> None:
    workers = worker_count(lab.scenario)
    labelled = sorted(item_name(node) for node in nodes(lab) if GPU_POOL_LABEL in node_labels(node))
    control_plane = sorted(item_name(node) for node in nodes(lab) if CONTROL_PLANE_LABEL in node_labels(node))
    placement: dict[str, list[JsonObject]] = {}
    for pod in mokka_pods(lab):
        placement.setdefault(pod_node(pod), []).append(pod)
    problems: list[str] = []
    if len(labelled) != workers:
        problems.append(f"{len(labelled)} nodes have label {GPU_POOL_LABEL}, expected {workers}: {labelled}")
    for node in labelled:
        pods = placement.get(node, [])
        if len(pods) != 1:
            problems.append(f"{node}: {len(pods)} Mokka pods, expected 1")
        elif not pod_ready(pods[0]):
            problems.append(f"{node}: Mokka pod {item_name(pods[0])} is not Ready")
    unexpected = sorted(node for node in placement if node not in labelled)
    if unexpected:
        problems.append(f"Mokka pods on nodes without label {GPU_POOL_LABEL}: {unexpected}")
    on_control_plane = sorted(node for node in control_plane if node in placement)
    if on_control_plane:
        problems.append(f"Mokka pods on the control plane: {on_control_plane}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_mokka_gpu_list(lab: Lab) -> None:
    pods = mokka_pods(lab)
    if not pods:
        raise CheckFailedError("no Mokka pods")
    expected = gpus_per_node(lab)
    model = gpu_model(lab)
    problems: list[str] = []
    for pod in pods:
        lines = board_lines(lab, pod)
        wrong_model = [line for line in lines if model not in line]
        if len(lines) != expected or wrong_model:
            problems.append(
                f"{pod_node(pod)}: {len(lines)} GPUs, expected {expected} of {model}; "
                f"lines without {model}: {wrong_model}"
            )
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_mokka_unique_uuids(lab: Lab) -> None:
    expected = worker_count(lab.scenario) * gpus_per_node(lab)
    uuids: list[str] = []
    for pod in mokka_pods(lab):
        for line in board_lines(lab, pod):
            match = GPU_UUID.search(line)
            if match is None:
                raise CheckFailedError(f"{pod_node(pod)}: no GPU UUID in nvidia-smi line {line!r}")
            uuids.append(match.group(1))
    if len(uuids) != expected or len(set(uuids)) != expected:
        raise CheckFailedError(
            f"expected {expected} different UUIDs, got {len(uuids)} with {len(set(uuids))} different"
        )


def container_env(daemonset: JsonObject, container_name: str) -> dict[str, str]:
    spec = as_object(field(daemonset, "spec", "template", "spec"), "spec.template.spec")
    # node-agent is a sidecar declared under initContainers.
    containers = [
        *as_list(spec.get("initContainers"), "spec.template.spec.initContainers"),
        *as_list(spec.get("containers"), "spec.template.spec.containers"),
    ]
    for container in containers:
        entry = as_object(container, "containers[]")
        if entry.get("name") == container_name:
            env = as_list(entry.get("env"), f"container {container_name} env")
            items = [as_object(item, "env[]") for item in env]
            return {
                as_str(item.get("name"), "env[].name"): as_str(item.get("value", ""), "env[].value")
                for item in items
            }
    raise UnexpectedJsonError(f"DaemonSet {item_name(daemonset)} has no container {container_name}")


def pod_daemonset_name(pod: JsonObject) -> str:
    owners = as_list(field(pod, "metadata", "ownerReferences"), "metadata.ownerReferences")
    owner = as_object(owners[0], "metadata.ownerReferences[0]")
    if owner.get("kind") != "DaemonSet":
        raise UnexpectedJsonError(f"pod {item_name(pod)} is not owned by a DaemonSet: {owner}")
    return as_str(owner.get("name"), "metadata.ownerReferences[0].name")


def check_mokka_kernel_log(lab: Lab) -> None:
    pods = mokka_pods(lab)
    if not pods:
        raise CheckFailedError("no Mokka pods")
    problems: list[str] = []
    for pod in pods:
        name = pod_daemonset_name(pod)
        daemonset = kubectl_json(lab, ["get", "daemonset", name, "-n", MOKKA_NAMESPACE])
        value = container_env(daemonset, MOKKA_CONTAINER).get(MOKKA_KMSG_ENV, "")
        if not value:
            problems.append(f"{pod_node(pod)}: DaemonSet {name} has no value for {MOKKA_KMSG_ENV}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def mokka_checks(lab: Lab) -> list[Check]:
    return [
        ("one Ready Mokka pod on every gpu-pool node, none on the control plane", check_mokka_pods),
        (
            f"nvidia-smi -L lists {gpus_per_node(lab)} {gpu_model(lab)} GPUs in every Mokka pod",
            check_mokka_gpu_list,
        ),
        ("all GPU UUIDs are different across nodes", check_mokka_unique_uuids),
        (f"kernel log enabled ({MOKKA_KMSG_ENV} set) on every Mokka DaemonSet", check_mokka_kernel_log),
    ]


def check_mokka(lab: Lab) -> bool:
    return run_checks(lab, mokka_checks(lab))
