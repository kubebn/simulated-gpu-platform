from lab.checking import (
    GPU_UUID,
    Check,
    CheckFailedError,
    delete_namespace,
    gpus_per_node,
    require_module_on,
    require_no_namespace,
    run_checks,
    scenario_modules,
    worker_names,
)
from lab.cluster import worker_count
from lab.command import CommandError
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
)
from lab.scenario import REPO_ROOT

GPU_NAMESPACE = "check-gpu"
GPU_MANIFEST = REPO_ROOT / "manifests" / "check-gpu.yaml"
STAGE_LABEL = "stage"
GPU_RESOURCE = "nvidia.com/gpu"
GPU_DRIVER = "gpu.nvidia.com"
DEVICE_PLUGIN_IMAGE = "k8s-device-plugin"
PCIE_ROOT = "resource.kubernetes.io/pcieRoot"
NUMA_NODE = "resource.kubernetes.io/numaNode"
SURPLUS_PODS = 2
GPU_WAIT_SECONDS = 180


def device_plugin_images(daemonset: JsonObject) -> list[str]:
    spec = as_object(field(daemonset, "spec", "template", "spec"), "spec.template.spec")
    containers = [
        *as_list(spec.get("initContainers", []), "spec.template.spec.initContainers"),
        *as_list(spec.get("containers"), "spec.template.spec.containers"),
    ]
    images = [as_str(as_object(c, "containers[]").get("image"), "containers[].image") for c in containers]
    return [image for image in images if DEVICE_PLUGIN_IMAGE in image]


def check_no_device_plugin(lab: Lab) -> None:
    problems: list[str] = []
    for daemonset in list_items(kubectl_json(lab, ["get", "daemonsets", "--all-namespaces"])):
        namespace = as_str(field(daemonset, "metadata", "namespace"), "metadata.namespace")
        for image in device_plugin_images(daemonset):
            problems.append(f"DaemonSet {namespace}/{item_name(daemonset)} runs {image}")
    for node in nodes(lab):
        allocatable = as_object(field(node, "status", "allocatable"), "status.allocatable")
        if GPU_RESOURCE in allocatable:
            problems.append(f"node {item_name(node)} advertises {GPU_RESOURCE}={allocatable[GPU_RESOURCE]!r}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def driver_slices(lab: Lab, driver: str) -> list[JsonObject]:
    slices = list_items(kubectl_json(lab, ["get", "resourceslices"]))
    return [item for item in slices if field(item, "spec", "driver") == driver]


def gpu_slices(lab: Lab) -> list[JsonObject]:
    return driver_slices(lab, GPU_DRIVER)


def slice_node(resource_slice: JsonObject) -> str:
    return as_str(field(resource_slice, "spec", "nodeName"), "spec.nodeName")


def slice_pool(resource_slice: JsonObject) -> str:
    return as_str(field(resource_slice, "spec", "pool", "name"), "spec.pool.name")


def slice_devices(resource_slice: JsonObject) -> list[JsonObject]:
    devices = as_list(field(resource_slice, "spec", "devices"), "spec.devices")
    return [as_object(device, "spec.devices[]") for device in devices]


def device_name(device: JsonObject) -> str:
    return as_str(device.get("name"), "spec.devices[].name")


def device_attributes(device: JsonObject) -> JsonObject:
    return as_object(device.get("attributes"), f"device {device_name(device)} attributes")


def check_slices(lab: Lab) -> None:
    workers = worker_names(lab)
    expected_workers = worker_count(lab.scenario)
    expected_devices = gpus_per_node(lab)
    per_node: dict[str, list[JsonObject]] = {}
    for resource_slice in gpu_slices(lab):
        per_node.setdefault(slice_node(resource_slice), []).append(resource_slice)
    problems: list[str] = []
    if len(workers) != expected_workers:
        problems.append(f"{len(workers)} worker nodes, expected {expected_workers}: {workers}")
    for node in workers:
        slices = per_node.get(node, [])
        if len(slices) != 1:
            problems.append(f"{node}: {len(slices)} {GPU_DRIVER} ResourceSlices, expected 1")
        elif len(slice_devices(slices[0])) != expected_devices:
            problems.append(f"{node}: {len(slice_devices(slices[0]))} devices, expected {expected_devices}")
    unexpected = sorted(node for node in per_node if node not in workers)
    if unexpected:
        problems.append(f"{GPU_DRIVER} ResourceSlices on non-worker nodes: {unexpected}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_topology(lab: Lab) -> None:
    problems: list[str] = []
    numa_per_node: dict[str, set[int]] = {node: set() for node in worker_names(lab)}
    for resource_slice in gpu_slices(lab):
        node = slice_node(resource_slice)
        for device in slice_devices(resource_slice):
            attributes = device_attributes(device)
            missing = [name for name in (PCIE_ROOT, NUMA_NODE) if name not in attributes]
            if missing:
                problems.append(f"{node}/{device_name(device)}: missing {missing}")
                continue
            numa = as_int(as_object(attributes[NUMA_NODE], NUMA_NODE).get("int"), f"{NUMA_NODE}.int")
            numa_per_node.setdefault(node, set()).add(numa)
    for node, numa_nodes in sorted(numa_per_node.items()):
        if not {0, 1} <= numa_nodes:
            problems.append(f"{node}: NUMA nodes {sorted(numa_nodes)}, expected 0 and 1")
    if problems:
        raise CheckFailedError("; ".join(problems))


def device_uuid(device: JsonObject) -> str:
    uuid = as_object(device_attributes(device).get("uuid"), "uuid attribute")
    return as_str(uuid.get("string"), "uuid.string")


def allocated_devices(claim: JsonObject) -> list[tuple[str, str]]:
    results = as_list(field(claim, "status", "allocation", "devices", "results"), "allocation results")
    entries = [as_object(result, "allocation.devices.results[]") for result in results]
    return [
        (as_str(entry.get("pool"), "results[].pool"), as_str(entry.get("device"), "results[].device"))
        for entry in entries
        if entry.get("driver") == GPU_DRIVER
    ]


def check_one_gpu_device(lab: Lab) -> None:
    listing = kubectl(lab, ["exec", "-n", GPU_NAMESPACE, "one-gpu", "--", "nvidia-smi", "-L"])
    lines = [line for line in listing.splitlines() if line.strip()]
    seen = [match.group(1) for match in (GPU_UUID.search(line) for line in lines) if match is not None]
    if len(lines) != 1 or len(seen) != 1:
        raise CheckFailedError(f"nvidia-smi -L in one-gpu must list exactly one GPU, got:\n{listing}")
    pod = kubectl_json(lab, ["get", "pod", "one-gpu", "-n", GPU_NAMESPACE])
    claim_name = as_str(
        field(pod, "status", "extendedResourceClaimStatus", "resourceClaimName"), "resourceClaimName"
    )
    claim = kubectl_json(lab, ["get", "resourceclaim", claim_name, "-n", GPU_NAMESPACE])
    devices = allocated_devices(claim)
    if len(devices) != 1:
        raise CheckFailedError(f"ResourceClaim {claim_name} allocates {len(devices)} GPUs: {devices}")
    published = {
        (slice_pool(item), device_name(device)): device_uuid(device)
        for item in gpu_slices(lab)
        for device in slice_devices(item)
    }
    if devices[0] not in published:
        raise CheckFailedError(f"allocated device {devices[0]} is not in any published ResourceSlice")
    if published[devices[0]] != seen[0]:
        raise CheckFailedError(
            f"nvidia-smi shows {seen[0]} but ResourceClaim {claim_name} allocated {devices[0]} "
            f"with UUID {published[devices[0]]}"
        )


def gpu_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", GPU_NAMESPACE]))


def pod_unschedulable(pod: JsonObject) -> bool:
    conditions = as_list(field(pod, "status", "conditions"), "status.conditions")
    for condition in conditions:
        entry = as_object(condition, "status.conditions[]")
        if entry.get("type") == "PodScheduled":
            return entry.get("status") == "False" and entry.get("reason") == "Unschedulable"
    return False


def check_gpu_capacity(lab: Lab) -> None:
    gpus = worker_count(lab.scenario) * gpus_per_node(lab)
    try:
        kubectl(
            lab,
            [
                "wait",
                "deployment/gpus",
                "-n",
                GPU_NAMESPACE,
                f"--for=jsonpath={{.status.readyReplicas}}={gpus - 1}",
                f"--timeout={GPU_WAIT_SECONDS}s",
            ],
        )
    except CommandError as error:
        pods = gpu_pods(lab)
        running_count = sum(1 for pod in pods if field(pod, "status", "phase") == "Running")
        raise CheckFailedError(
            f"{gpus} pods did not get a GPU within {GPU_WAIT_SECONDS}s: "
            f"{running_count} Running of {len(pods)}; {error}"
        ) from error
    pods = gpu_pods(lab)
    running = [item_name(pod) for pod in pods if field(pod, "status", "phase") == "Running"]
    others = [pod for pod in pods if field(pod, "status", "phase") != "Running"]
    not_unschedulable = [item_name(pod) for pod in others if not pod_unschedulable(pod)]
    if len(running) != gpus or len(others) != SURPLUS_PODS or not_unschedulable:
        raise CheckFailedError(
            f"expected {gpus} Running and {SURPLUS_PODS} Unschedulable, got {len(running)} Running and "
            f"{len(others)} others; others not Unschedulable: {not_unschedulable}"
        )


def check_allocations(lab: Lab) -> None:
    claims = list_items(kubectl_json(lab, ["get", "resourceclaims", "-n", GPU_NAMESPACE]))
    allocated = [
        device
        for claim in claims
        if field(claim, "status", "allocation") is not None
        for device in allocated_devices(claim)
    ]
    published = {(slice_pool(item), device_name(d)) for item in gpu_slices(lab) for d in slice_devices(item)}
    problems: list[str] = []
    if len(set(allocated)) != len(allocated):
        problems.append(f"devices given out more than once: {sorted(allocated)}")
    if set(allocated) != published:
        problems.append(
            f"allocated {len(set(allocated))} devices, published {len(published)}; "
            f"not allocated: {sorted(published - set(allocated))}; "
            f"allocated but not published: {sorted(set(allocated) - published)}"
        )
    if problems:
        raise CheckFailedError("; ".join(problems))


def gpu_checks(lab: Lab) -> list[Check]:
    return [
        ("no NVIDIA device plugin DaemonSet and no node advertises nvidia.com/gpu", check_no_device_plugin),
        (
            f"every worker publishes one {GPU_DRIVER} ResourceSlice with {gpus_per_node(lab)} devices",
            check_slices,
        ),
        ("every device has pcieRoot and numaNode, NUMA nodes 0 and 1 on every worker", check_topology),
        ("one-gpu: nvidia-smi -L shows exactly the device allocated to it", check_one_gpu_device),
        (f"every GPU is used, {SURPLUS_PODS} surplus pods are Pending and Unschedulable", check_gpu_capacity),
        ("allocated devices are all different and equal the published devices", check_allocations),
    ]


def deploy_gpu_workload(lab: Lab) -> None:
    kubectl(lab, ["apply", "-f", str(GPU_MANIFEST), "-l", f"{STAGE_LABEL}=first"])
    try:
        kubectl(lab, ["wait", "--for=condition=Ready", "pod/one-gpu", "-n", GPU_NAMESPACE, "--timeout=120s"])
    except CommandError as error:
        raise CheckFailedError(f"pod one-gpu did not become Ready in 120s: {error}") from error
    kubectl(lab, ["apply", "-f", str(GPU_MANIFEST), "-l", f"{STAGE_LABEL}=second"])
    # The manifest holds the replicas of hgx; every GPU gets a pod, one of them is one-gpu, plus the surplus.
    gpus = worker_count(lab.scenario) * gpus_per_node(lab)
    replicas = gpus + SURPLUS_PODS - 1
    kubectl(lab, ["scale", "deployment/gpus", "-n", GPU_NAMESPACE, f"--replicas={replicas}"])


def check_gpu(lab: Lab) -> bool:
    require_module_on(lab, "gpu", "gpuDra", scenario_modules(lab).gpuDra)
    require_no_namespace(lab, GPU_NAMESPACE)
    try:
        deploy_gpu_workload(lab)
        return run_checks(lab, gpu_checks(lab))
    finally:
        delete_namespace(lab, GPU_NAMESPACE)
        left = list_items(kubectl_json(lab, ["get", "resourceclaims", "-n", GPU_NAMESPACE]))
        if left:
            raise CheckFailedError(f"ResourceClaims left in {GPU_NAMESPACE}: {[item_name(c) for c in left]}")
