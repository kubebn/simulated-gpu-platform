"""`mise run check rack`: simulated NICs, NVLink domains and ComputeDomain.

No RDMA or NVLink traffic is tested.
"""

import json
import time

import yaml

from lab.checking import (
    Check,
    CheckFailedError,
    delete_namespace,
    gpus_per_node,
    pod_ready,
    require_module_on,
    require_no_namespace,
    run_checks,
    scenario_modules,
    unschedulable_message,
    worker_names,
)
from lab.checks_gpu import (
    GPU_DRIVER,
    NUMA_NODE,
    check_slices,
    device_attributes,
    device_name,
    driver_slices,
    slice_devices,
    slice_node,
    slice_pool,
)
from lab.cluster import GPU_OPERATOR_NAMESPACE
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
)
from lab.scenario import REPO_ROOT, LabError

RACK_NAMESPACE = "check-rack"
RACK_MANIFEST = REPO_ROOT / "manifests" / "check-rack.yaml"
MOKKA_RACK_VALUES = REPO_ROOT / "values" / "mokka-rack.yaml"
NIC_DRIVER = "dra.net"
DOMAIN = "rack-1"
DOMAIN_NODES = ("rack-worker", "rack-worker2")
GPU_NIC_POD = "gpu-nic"
PCIE_ROOT_POD = "gpu-nic-same-pcie-root"
DOMAIN_PODS = ("imex-rack-worker", "imex-rack-worker2")
IMEX_DAEMON_LABEL = "resource.nvidia.com/computeDomain"
IMEX_CHANNELS = "/dev/nvidia-caps-imex-channels"
RDMA_DEVICES = "/dev/infiniband"
POD_READY_SECONDS = 180
DOMAIN_READY_SECONDS = 180
UNSCHEDULABLE_SECONDS = 60
STAYS_PENDING_SECONDS = 15
RECOVERY_SECONDS = 120
IMEX_CONFIG = "/imexd/imexd.cfg"
IMEX_CONNECT_SECONDS = 60
POLL_SECONDS = 2


class RackValuesError(LabError):
    pass


def check_nic_slices(lab: Lab) -> None:
    per_node: dict[str, int] = {}
    for resource_slice in driver_slices(lab, NIC_DRIVER):
        node = slice_node(resource_slice)
        per_node[node] = per_node.get(node, 0) + len(slice_devices(resource_slice))
    missing = [node for node in worker_names(lab) if per_node.get(node, 0) == 0]
    if missing:
        raise CheckFailedError(
            f"no {NIC_DRIVER} devices published on workers {missing}; devices per node: {per_node}"
        )


def numa_nodes(lab: Lab) -> dict[tuple[str, str, str], int]:
    published: dict[tuple[str, str, str], int] = {}
    for driver in (GPU_DRIVER, NIC_DRIVER):
        for resource_slice in driver_slices(lab, driver):
            for device in slice_devices(resource_slice):
                attributes = device_attributes(device)
                if NUMA_NODE in attributes:
                    numa = as_int(as_object(attributes[NUMA_NODE], NUMA_NODE).get("int"), f"{NUMA_NODE}.int")
                    published[(driver, slice_pool(resource_slice), device_name(device))] = numa
    return published


def claim_devices(lab: Lab, pod: str) -> list[tuple[str, str, str]]:
    document = kubectl_json(lab, ["get", "pod", pod, "-n", RACK_NAMESPACE])
    statuses = as_list(field(document, "status", "resourceClaimStatuses"), "status.resourceClaimStatuses")
    if len(statuses) != 1:
        raise CheckFailedError(f"pod {pod} has {len(statuses)} resource claims, expected 1: {statuses}")
    claim_name = as_str(
        as_object(statuses[0], "resourceClaimStatuses[]").get("resourceClaimName"), "claim name"
    )
    claim = kubectl_json(lab, ["get", "resourceclaim", claim_name, "-n", RACK_NAMESPACE])
    results = as_list(field(claim, "status", "allocation", "devices", "results"), "allocation results")
    entries = [as_object(result, "allocation.devices.results[]") for result in results]
    return [
        (
            as_str(entry.get("driver"), "results[].driver"),
            as_str(entry.get("pool"), "results[].pool"),
            as_str(entry.get("device"), "results[].device"),
        )
        for entry in entries
    ]


def wait_for_pod_ready(lab: Lab, pod: str) -> None:
    try:
        kubectl(
            lab,
            [
                "wait",
                "--for=condition=Ready",
                f"pod/{pod}",
                "-n",
                RACK_NAMESPACE,
                f"--timeout={POD_READY_SECONDS}s",
            ],
        )
    except CommandError as error:
        raise CheckFailedError(f"pod {pod} did not become Ready in {POD_READY_SECONDS}s: {error}") from error


def check_gpu_with_nic_on_one_numa_node(lab: Lab) -> None:
    wait_for_pod_ready(lab, GPU_NIC_POD)
    devices = claim_devices(lab, GPU_NIC_POD)
    drivers = sorted(driver for driver, _, _ in devices)
    if drivers != sorted([GPU_DRIVER, NIC_DRIVER]):
        raise CheckFailedError(f"claim of {GPU_NIC_POD} allocated devices of drivers {drivers}: {devices}")
    published = numa_nodes(lab)
    unknown = [device for device in devices if device not in published]
    if unknown:
        raise CheckFailedError(f"allocated devices without {NUMA_NODE} in a ResourceSlice: {unknown}")
    numa = {device: published[device] for device in devices}
    if len(set(numa.values())) != 1:
        raise CheckFailedError(f"GPU and NIC of {GPU_NIC_POD} are on different NUMA nodes: {numa}")


def check_pod_sees_gpu_and_rdma_files(lab: Lab) -> None:
    listing = kubectl(lab, ["exec", "-n", RACK_NAMESPACE, GPU_NIC_POD, "--", "nvidia-smi", "-L"])
    gpus = [line for line in listing.splitlines() if line.strip()]
    if len(gpus) != 1:
        raise CheckFailedError(f"nvidia-smi -L in {GPU_NIC_POD} must list exactly one GPU, got:\n{listing}")
    files = kubectl(lab, ["exec", "-n", RACK_NAMESPACE, GPU_NIC_POD, "--", "ls", RDMA_DEVICES]).split()
    if not files:
        raise CheckFailedError(f"{RDMA_DEVICES} in {GPU_NIC_POD} is empty: the pod has no RDMA device files")


def check_impossible_claim_stays_pending(lab: Lab) -> None:
    deadline = time.monotonic() + UNSCHEDULABLE_SECONDS
    while True:
        pod = kubectl_json(lab, ["get", "pod", PCIE_ROOT_POD, "-n", RACK_NAMESPACE])
        phase = field(pod, "status", "phase")
        if phase != "Pending":
            raise CheckFailedError(
                f"pod {PCIE_ROOT_POD} is {phase}, but no GPU and NIC share a PCIe root on a GB300 tray; "
                f"claim devices: {claim_devices(lab, PCIE_ROOT_POD)}"
            )
        message = unschedulable_message(pod)
        if message is not None:
            break
        if time.monotonic() >= deadline:
            raise CheckFailedError(
                f"pod {PCIE_ROOT_POD} has no Unschedulable condition after {UNSCHEDULABLE_SECONDS}s: "
                f"{field(pod, 'status')}"
            )
        time.sleep(POLL_SECONDS)
    print(f"  scheduler says for {PCIE_ROOT_POD}: Unschedulable: {message}")
    time.sleep(STAYS_PENDING_SECONDS)
    again = kubectl_json(lab, ["get", "pod", PCIE_ROOT_POD, "-n", RACK_NAMESPACE])
    if field(again, "status", "phase") != "Pending" or unschedulable_message(again) is None:
        raise CheckFailedError(
            f"pod {PCIE_ROOT_POD} did not stay Pending and Unschedulable: {field(again, 'status')}"
        )


def expected_clique(node: str) -> str:
    # A clique ID is the UUID of the NVLink domain and the ID of the clique (values/mokka-rack.yaml).
    document = as_object(yaml.safe_load(MOKKA_RACK_VALUES.read_text()), str(MOKKA_RACK_VALUES))
    topology = as_object(document.get("topology"), "topology")
    domains = as_list(topology.get("domains"), "topology.domains")
    for domain in domains:
        entry = as_object(domain, "domains[]")
        for clique in as_list(entry.get("cliques"), "cliques"):
            clique_entry = as_object(clique, "cliques[]")
            if node in as_list(clique_entry.get("nodes"), "cliques[].nodes"):
                uuid = as_str(entry.get("uuid"), "domains[].uuid")
                return f"{uuid}.{as_int(clique_entry.get('id'), 'cliques[].id')}"
    raise RackValuesError(f"{MOKKA_RACK_VALUES}: node {node} is in no clique")


def domain_document(lab: Lab) -> JsonObject:
    return kubectl_json(lab, ["get", "computedomain", DOMAIN, "-n", RACK_NAMESPACE])


def domain_nodes(domain: JsonObject) -> dict[str, tuple[str, str]]:
    nodes = field(domain, "status", "nodes")
    if nodes is None:
        return {}
    entries = [as_object(node, "status.nodes[]") for node in as_list(nodes, "status.nodes")]
    return {
        as_str(entry.get("name"), "nodes[].name"): (
            as_str(entry.get("cliqueID"), "nodes[].cliqueID"),
            as_str(entry.get("status"), "nodes[].status"),
        )
        for entry in entries
    }


def check_domain_ready(lab: Lab) -> None:
    try:
        kubectl(
            lab,
            [
                "wait",
                f"computedomain/{DOMAIN}",
                "-n",
                RACK_NAMESPACE,
                "--for=jsonpath={.status.status}=Ready",
                f"--timeout={DOMAIN_READY_SECONDS}s",
            ],
        )
    except CommandError as error:
        raise CheckFailedError(
            f"ComputeDomain {DOMAIN} is not Ready after {DOMAIN_READY_SECONDS}s: "
            f"{field(domain_document(lab), 'status')}; {error}"
        ) from error
    for pod in DOMAIN_PODS:
        wait_for_pod_ready(lab, pod)


def check_domain_pods_see_channel0_only(lab: Lab) -> None:
    problems: list[str] = []
    for pod in DOMAIN_PODS:
        channels = kubectl(lab, ["exec", "-n", RACK_NAMESPACE, pod, "--", "ls", IMEX_CHANNELS]).split()
        if channels != ["channel0"]:
            problems.append(f"{pod}: {IMEX_CHANNELS} holds {channels}, expected ['channel0']")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_domain_nodes_in_one_clique(lab: Lab) -> None:
    nodes = domain_nodes(domain_document(lab))
    expected = {node: expected_clique(node) for node in DOMAIN_NODES}
    if set(nodes) != set(DOMAIN_NODES):
        raise CheckFailedError(
            f"ComputeDomain {DOMAIN} lists nodes {sorted(nodes)}, expected {list(DOMAIN_NODES)}"
        )
    wrong = {node: nodes[node][0] for node in DOMAIN_NODES if nodes[node][0] != expected[node]}
    if wrong or len(set(expected.values())) != 1:
        raise CheckFailedError(
            f"cliques of the ComputeDomain nodes {wrong or nodes} differ from "
            f"values/mokka-rack.yaml: {expected}"
        )


def daemon_pods(lab: Lab, domain_uid: str) -> dict[str, tuple[str, bool]]:
    pods = list_items(
        kubectl_json(
            lab, ["get", "pods", "-n", GPU_OPERATOR_NAMESPACE, "-l", f"{IMEX_DAEMON_LABEL}={domain_uid}"]
        )
    )
    return {
        item_name(pod): (as_str(field(pod, "spec", "nodeName"), "spec.nodeName"), pod_ready(pod))
        for pod in pods
    }


def domain_state(domain: JsonObject, daemons: dict[str, tuple[str, bool]]) -> str:
    nodes = {node: status for node, (_, status) in sorted(domain_nodes(domain).items())}
    ready = {node: ready for node, ready in sorted(daemons.values())}
    return f"domain {field(domain, 'status', 'status')}; node status {nodes}; IMEX daemon pod Ready {ready}"


def imex_members(lab: Lab, daemon: str) -> dict[str, dict[str, str]]:
    # The members this daemon can reach, each with the connection states it reports itself.
    command = ["nvidia-imex-ctl", "-N", "-j", "-c", IMEX_CONFIG]
    text = kubectl(lab, ["exec", daemon, "-n", GPU_OPERATOR_NAMESPACE, "--", *command])
    slots = as_object(as_object(json.loads(text), "nvidia-imex-ctl").get("nodes"), "nodes")
    members: dict[str, dict[str, str]] = {}
    for slot, value in slots.items():
        node = as_object(value, f"nodes.{slot}")
        if node.get("status") == "READY":
            connections = as_object(node.get("connections"), f"nodes.{slot}.connections")
            members[slot] = {
                peer: as_str(as_object(state, "connection").get("status"), "connection.status")
                for peer, state in connections.items()
            }
    return members


def imex_connected(lab: Lab) -> None:
    domain_uid = as_str(field(domain_document(lab), "metadata", "uid"), "metadata.uid")
    daemons = daemon_pods(lab, domain_uid)
    problems: list[str] = []
    for daemon, (node, _) in sorted(daemons.items()):
        members = imex_members(lab, daemon)
        if len(members) != len(DOMAIN_NODES):
            problems.append(f"the daemon on {node} reaches {len(members)} of {len(DOMAIN_NODES)} members")
            continue
        problems += [
            f"seen from {node}, member {member} to {peer} is {members[member].get(peer)}"
            for member in members
            for peer in members
            if members[member].get(peer) != "CONNECTED"
        ]
    if len(daemons) != len(DOMAIN_NODES):
        problems.append(f"{len(daemons)} IMEX daemon pods, expected {len(DOMAIN_NODES)}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_imex_connected(lab: Lab) -> None:
    # A ComputeDomain is Ready even when its members cannot reach each other, so ask the daemons.
    deadline = time.monotonic() + IMEX_CONNECT_SECONDS
    while True:
        try:
            imex_connected(lab)
        except (CheckFailedError, CommandError) as error:
            if time.monotonic() >= deadline:
                raise CheckFailedError(f"not connected after {IMEX_CONNECT_SECONDS}s: {error}") from error
            time.sleep(POLL_SECONDS)
        else:
            return


def check_domain_recovers_after_imex_daemon_deleted(lab: Lab) -> None:
    domain_uid = as_str(field(domain_document(lab), "metadata", "uid"), "metadata.uid")
    before = daemon_pods(lab, domain_uid)
    victims = sorted(name for name, (node, _) in before.items() if node == DOMAIN_NODES[1])
    if len(before) != len(DOMAIN_NODES) or len(victims) != 1:
        raise CheckFailedError(
            f"expected one IMEX daemon pod on each of {list(DOMAIN_NODES)}, found {before}"
        )
    kubectl(lab, ["delete", "pod", victims[0], "-n", GPU_OPERATOR_NAMESPACE, "--wait=true"])
    # The docs do not say what the domain looks like in between, so every state seen is printed.
    print(
        f"  deleted IMEX daemon pod {victims[0]} on {DOMAIN_NODES[1]}; "
        "states seen until the domain is Ready again:"
    )
    started = time.monotonic()
    last = ""
    while True:
        domain = domain_document(lab)
        daemons = daemon_pods(lab, domain_uid)
        state = domain_state(domain, daemons)
        elapsed = time.monotonic() - started
        if state != last:
            print(f"    +{elapsed:3.0f}s {state}")
            last = state
        # Ready alone proves nothing right after the deletion: the controller may not have noticed it yet, so
        # the daemon on that node must also be a new pod, and Ready.
        replaced = any(name not in before for name in daemons)
        if (
            field(domain, "status", "status") == "Ready"
            and replaced
            and all(ready for _, ready in daemons.values())
        ):
            return
        if elapsed >= RECOVERY_SECONDS:
            raise CheckFailedError(
                f"ComputeDomain {DOMAIN} is not Ready again {RECOVERY_SECONDS}s after IMEX daemon pod "
                f"{victims[0]} was deleted; last state: {state}"
            )
        time.sleep(POLL_SECONDS)


def rack_checks(lab: Lab) -> list[Check]:
    return [
        (
            f"every worker publishes one {GPU_DRIVER} ResourceSlice with {gpus_per_node(lab)} devices",
            check_slices,
        ),
        (f"every worker publishes {NIC_DRIVER} NIC devices", check_nic_slices),
        (
            f"{GPU_NIC_POD}: one GPU and one RDMA NIC on the same NUMA node",
            check_gpu_with_nic_on_one_numa_node,
        ),
        (
            f"{GPU_NIC_POD}: nvidia-smi shows one GPU, {RDMA_DEVICES} has files",
            check_pod_sees_gpu_and_rdma_files,
        ),
        (
            f"{PCIE_ROOT_POD}: a claim for a GPU and a NIC on one PCIe root stays Pending, Unschedulable",
            check_impossible_claim_stays_pending,
        ),
        (f"ComputeDomain {DOMAIN} with two nodes is Ready, both pods Running", check_domain_ready),
        (f"both pods see {IMEX_CHANNELS}/channel0 only", check_domain_pods_see_channel0_only),
        (
            "both nodes are in the clique that values/mokka-rack.yaml gives them",
            check_domain_nodes_in_one_clique,
        ),
        ("the two members are connected to each other (nvidia-imex-ctl)", check_imex_connected),
        (
            f"after one IMEX daemon pod is deleted, the domain is Ready again within {RECOVERY_SECONDS}s",
            check_domain_recovers_after_imex_daemon_deleted,
        ),
        ("the two members are connected again", check_imex_connected),
    ]


def check_rack(lab: Lab) -> bool:
    modules = scenario_modules(lab)
    require_module_on(lab, "rack", "gpuDra", modules.gpuDra)
    require_module_on(lab, "rack", "nic", modules.nic)
    require_module_on(lab, "rack", "computeDomain", modules.computeDomain)
    require_no_namespace(lab, RACK_NAMESPACE)
    try:
        kubectl(lab, ["apply", "-f", str(RACK_MANIFEST)])
        return run_checks(lab, rack_checks(lab))
    finally:
        delete_namespace(lab, RACK_NAMESPACE)
        left = list_items(kubectl_json(lab, ["get", "resourceclaims", "-n", RACK_NAMESPACE]))
        if left:
            raise CheckFailedError(f"ResourceClaims left in {RACK_NAMESPACE}: {[item_name(c) for c in left]}")
