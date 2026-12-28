import re
import time
from collections.abc import Callable

from lab.cluster import worker_count
from lab.command import CommandError
from lab.kube import (
    JsonObject,
    Lab,
    UnexpectedJsonError,
    as_int,
    as_list,
    as_object,
    as_str,
    docker_exec,
    field,
    find_lab,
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
from lab.scenario import REPO_ROOT, LabError

NAMESPACE = "check-core"
MANIFEST = REPO_ROOT / "manifests" / "check-web.yaml"
WEB_REPLICAS = 3
REQUEST_COUNT = 30
SERVICE_CONVERGENCE_SECONDS = 10
KUBE_PROXY_REPLACEMENT = re.compile(r"^KubeProxyReplacement:\s+True\b", re.MULTILINE)

MOKKA_NAMESPACE = "mokka"
MOKKA_SELECTOR = "app.kubernetes.io/name=nvml-mock"
MOKKA_CONTAINER = "node-agent"
MOKKA_KMSG_ENV = "MOCK_NVML_KMSG"
GPU_POOL_LABEL = "gpu-pool"
CONTROL_PLANE_LABEL = "node-role.kubernetes.io/control-plane"
GPUS_PER_NODE = 8
GPU_MODEL = "H100"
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
GPU_UUID = re.compile(r"\(UUID: (GPU-[0-9a-fA-F-]+)\)")


class UnknownCheckError(LabError):
    pass


class CheckFailedError(LabError):
    pass


class NamespaceExistsError(LabError):
    pass


class ClusterConfigError(LabError):
    pass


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
    if len(placement) != WEB_REPLICAS or len(set(placement.values())) != WEB_REPLICAS:
        raise CheckFailedError(f"expected {WEB_REPLICAS} pods on different nodes: {placement}")


def mokka_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", MOKKA_NAMESPACE, "-l", MOKKA_SELECTOR]))


def pod_ready(pod: JsonObject) -> bool:
    conditions = as_list(field(pod, "status", "conditions"), "status.conditions")
    for condition in conditions:
        entry = as_object(condition, "status.conditions[]")
        if entry.get("type") == "Ready":
            return entry.get("status") == "True"
    return False


def node_labels(node: JsonObject) -> JsonObject:
    return as_object(field(node, "metadata", "labels"), "metadata.labels")


def gpu_listing(lab: Lab, pod: JsonObject) -> list[str]:
    output = kubectl(
        lab,
        ["exec", "-n", MOKKA_NAMESPACE, item_name(pod), "-c", MOKKA_CONTAINER, "--", "nvidia-smi", "-L"],
    )
    return [line for line in output.splitlines() if line.strip()]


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
    problems: list[str] = []
    for pod in pods:
        lines = gpu_listing(lab, pod)
        wrong_model = [line for line in lines if GPU_MODEL not in line]
        if len(lines) != GPUS_PER_NODE or wrong_model:
            problems.append(
                f"{pod_node(pod)}: {len(lines)} GPUs, expected {GPUS_PER_NODE} of {GPU_MODEL}; "
                f"lines without {GPU_MODEL}: {wrong_model}"
            )
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_mokka_unique_uuids(lab: Lab) -> None:
    expected = worker_count(lab.scenario) * GPUS_PER_NODE
    uuids: list[str] = []
    for pod in mokka_pods(lab):
        for line in gpu_listing(lab, pod):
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


def gpu_slices(lab: Lab) -> list[JsonObject]:
    slices = list_items(kubectl_json(lab, ["get", "resourceslices"]))
    return [item for item in slices if field(item, "spec", "driver") == GPU_DRIVER]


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


def worker_names(lab: Lab) -> list[str]:
    return sorted(item_name(node) for node in nodes(lab) if CONTROL_PLANE_LABEL not in node_labels(node))


def check_slices(lab: Lab) -> None:
    workers = worker_names(lab)
    expected_workers = worker_count(lab.scenario)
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
        elif len(slice_devices(slices[0])) != GPUS_PER_NODE:
            problems.append(f"{node}: {len(slice_devices(slices[0]))} devices, expected {GPUS_PER_NODE}")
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
    gpus = worker_count(lab.scenario) * GPUS_PER_NODE
    deployment = kubectl_json(lab, ["get", "deployment", "gpus", "-n", GPU_NAMESPACE])
    replicas = as_int(field(deployment, "spec", "replicas"), "spec.replicas")
    if replicas + 1 != gpus + SURPLUS_PODS:
        raise CheckFailedError(
            f"manifests/check-gpu.yaml asks for {replicas + 1} GPUs, expected workers*{GPUS_PER_NODE}+"
            f"{SURPLUS_PODS} = {gpus + SURPLUS_PODS}; fix replicas in the manifest"
        )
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


CORE_CHECKS: list[tuple[str, Callable[[Lab], None]]] = [
    ("all nodes Ready", check_nodes_ready),
    ("no kube-proxy DaemonSet", check_no_kube_proxy),
    ("no KUBE-SVC iptables rules on any node", check_no_kube_svc_rules),
    ("Cilium KubeProxyReplacement True", check_cilium_replacement),
    (f"DNS and ClusterIP: {REQUEST_COUNT} requests reach all {WEB_REPLICAS} pods", check_dns_and_cluster_ip),
    ("NodePort answers on every node", check_node_port),
    (f"{WEB_REPLICAS} web pods on different nodes", check_pods_spread),
]

MOKKA_CHECKS: list[tuple[str, Callable[[Lab], None]]] = [
    ("one Ready Mokka pod on every gpu-pool node, none on the control plane", check_mokka_pods),
    (f"nvidia-smi -L lists {GPUS_PER_NODE} {GPU_MODEL} GPUs in every Mokka pod", check_mokka_gpu_list),
    ("all GPU UUIDs are different across nodes", check_mokka_unique_uuids),
    (f"kernel log enabled ({MOKKA_KMSG_ENV} set) on every Mokka DaemonSet", check_mokka_kernel_log),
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


def require_no_namespace(lab: Lab, namespace: str) -> None:
    existing = kubectl(lab, ["get", "namespace", namespace, "--ignore-not-found", "-o", "name"])
    if existing.strip():
        raise NamespaceExistsError(f"namespace {namespace} already exists; delete it first")


def deploy_workload(lab: Lab) -> None:
    kubectl(lab, ["apply", "-f", str(MANIFEST)])
    kubectl(lab, ["rollout", "status", "deployment/web", "-n", NAMESPACE, "--timeout=180s"])
    kubectl(lab, ["wait", "--for=condition=Ready", "pod/probe", "-n", NAMESPACE, "--timeout=180s"])


def delete_namespace(lab: Lab, namespace: str) -> None:
    kubectl(lab, ["delete", "namespace", namespace, "--ignore-not-found", "--wait=true", "--timeout=180s"])


def check_core(lab: Lab) -> bool:
    require_no_namespace(lab, NAMESPACE)
    try:
        deploy_workload(lab)
        return run_checks(lab, CORE_CHECKS)
    finally:
        delete_namespace(lab, NAMESPACE)


def check_mokka(lab: Lab) -> bool:
    return run_checks(lab, MOKKA_CHECKS)


GPU_CHECKS: list[tuple[str, Callable[[Lab], None]]] = [
    ("no NVIDIA device plugin DaemonSet and no node advertises nvidia.com/gpu", check_no_device_plugin),
    (f"every worker publishes one {GPU_DRIVER} ResourceSlice with {GPUS_PER_NODE} devices", check_slices),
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


def check_gpu(lab: Lab) -> bool:
    require_no_namespace(lab, GPU_NAMESPACE)
    try:
        deploy_gpu_workload(lab)
        return run_checks(lab, GPU_CHECKS)
    finally:
        delete_namespace(lab, GPU_NAMESPACE)
        left = list_items(kubectl_json(lab, ["get", "resourceclaims", "-n", GPU_NAMESPACE]))
        if left:
            raise CheckFailedError(f"ResourceClaims left in {GPU_NAMESPACE}: {[item_name(c) for c in left]}")


CHECKS: dict[str, Callable[[Lab], bool]] = {"core": check_core, "mokka": check_mokka, "gpu": check_gpu}


def run(name: str) -> bool:
    if name not in CHECKS:
        raise UnknownCheckError(f"unknown check {name!r}; known checks: {sorted(CHECKS)}")
    return CHECKS[name](find_lab())
