import re
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from lab.checking import (
    CheckFailedError,
    NamespaceExistsError,
    check_failure,
    delete_namespace,
    pod_ready,
    require_no_namespace,
    worker_names,
)
from lab.checks_alerts import check_quiet, namespace_exists, our_rules
from lab.checks_gpu import allocated_devices
from lab.checks_health import HEALTH_CHECKS, breaker_status, cordoned, fault_conditions
from lab.checks_monitoring import MONITORING_NAMESPACE, wait_until_ok
from lab.checks_quiet import SETTLE_MAX_SECONDS, SETTLE_QUIET_SECONDS, quiet_baseline
from lab.command import CommandError
from lab.experiment_file import (
    ALL_WORKERS,
    DETECTABLE_MODULES,
    KERNEL_LOG_GPU,
    SINGLE_GPU_TARGETS,
    Expect,
    Experiment,
    load_experiment,
)
from lab.inject import Step, Target, kernel_log_worker, run_step
from lab.kube import (
    JsonObject,
    Lab,
    as_list,
    as_object,
    as_str,
    find_lab,
    item_name,
    kubectl,
    kubectl_json,
    list_items,
    nodes,
    pod_node,
)
from lab.kube import field as json_field
from lab.results import (
    RESULTS,
    Progress,
    Result,
    print_table,
    save_logs,
    save_state,
    say,
    write_result,
)
from lab.scenario import REPO_ROOT, LabError

WORKLOAD_MANIFEST = REPO_ROOT / "manifests" / "workload.yaml"
WORKLOAD_NAMESPACE = "workload"
WORKLOAD_DEPLOYMENT = "trainer"
WORKLOAD_WAIT_SECONDS = 180
GPU_DEVICE = re.compile(r"gpu-([0-9]+)")
GPU_ALERT_PREFIX = "Gpu"
QUIET_STATE = "inactive"
BREAKER_TRIPPED_STATUS = "TRIPPED"
HOSTNAME_LABEL = "kubernetes.io/hostname"
POLL_SECONDS = 1


class ScenarioMismatchError(LabError):
    pass


class ModuleOffError(LabError):
    pass


class HealthyStartError(LabError):
    pass


class ExperimentFailedError(LabError):
    pass


@dataclass(frozen=True)
class Workload:
    node: str
    gpu: int
    uid: str


@dataclass(frozen=True)
class Run:
    experiment: Experiment
    workload: Workload
    targets: tuple[Target, ...]


def modules_on(lab: Lab) -> tuple[str, ...]:
    return tuple(name for name, namespace in DETECTABLE_MODULES.items() if namespace_exists(lab, namespace))


def require_runnable(lab: Lab, experiment: Experiment, on: tuple[str, ...]) -> None:
    if experiment.scenario != lab.scenario:
        raise ScenarioMismatchError(
            f"experiment {experiment.id} is for scenario {experiment.scenario!r}, "
            f"but the running lab is {lab.scenario!r}"
        )
    off = [name for name in experiment.needs if name not in on]
    if off:
        raise ModuleOffError(
            f"experiment {experiment.id} needs the modules {off}, which are off in this cluster"
        )
    if (experiment.expect.alerts or experiment.expect.no_gpu_blame) and "monitoring" not in on:
        raise ModuleOffError(
            f"experiment {experiment.id} expects alerts {list(experiment.expect.alerts)} or no GPU blame, "
            "but the module monitoring is off in this cluster"
        )


def check_healthy(lab: Lab) -> None:
    checks = list(HEALTH_CHECKS)
    if namespace_exists(lab, MONITORING_NAMESPACE):
        checks.append(("no alert of ours is pending or firing", check_quiet))
    problems = [
        f"{what}: {failure}"
        for what, failure in ((what, check_failure(lab, check)) for what, check in checks)
        if failure is not None
    ]
    if problems:
        raise CheckFailedError("; ".join(problems))


def pod_gpu(lab: Lab, pod: JsonObject) -> Target:
    claim_name = as_str(
        json_field(pod, "status", "extendedResourceClaimStatus", "resourceClaimName"), "resourceClaimName"
    )
    claim = kubectl_json(lab, ["get", "resourceclaim", claim_name, "-n", WORKLOAD_NAMESPACE])
    devices = allocated_devices(claim)
    if len(devices) != 1:
        raise ExperimentFailedError(f"ResourceClaim {claim_name} allocates {len(devices)} GPUs: {devices}")
    match = GPU_DEVICE.fullmatch(devices[0][1])
    if match is None:
        raise ExperimentFailedError(f"device {devices[0][1]!r} of {claim_name} is not named gpu-<index>")
    return Target(node=pod_node(pod), gpu=int(match.group(1)))


def has_gpu_claim(pod: JsonObject) -> bool:
    status = as_object(pod.get("status"), "pod status")
    return status.get("extendedResourceClaimStatus") is not None


def pod_uid(pod: JsonObject) -> str:
    return as_str(json_field(pod, "metadata", "uid"), "metadata.uid")


def workload_pods(lab: Lab) -> list[JsonObject]:
    return list_items(kubectl_json(lab, ["get", "pods", "-n", WORKLOAD_NAMESPACE]))


def pod_running(pod: JsonObject) -> bool:
    return json_field(pod, "status", "phase") == "Running" and pod_ready(pod)


def waiting_reasons(pods: list[JsonObject]) -> set[str]:
    reasons: set[str] = set()
    for pod in pods:
        statuses = as_list(
            as_object(pod.get("status"), "pod status").get("containerStatuses", []), "containerStatuses"
        )
        for status in statuses:
            waiting = as_object(json_field(as_object(status, "containerStatuses[]"), "state"), "state").get(
                "waiting"
            )
            if waiting is not None:
                reasons.add(as_str(as_object(waiting, "state.waiting").get("reason"), "state.waiting.reason"))
    return reasons


def kernel_log_manifest(node: str) -> str:
    # A preferred affinity: the pod starts on the node that reads the kernel log, but can still leave it.
    documents = list(yaml.safe_load_all(WORKLOAD_MANIFEST.read_text()))
    for document in documents:
        entry = as_object(document, str(WORKLOAD_MANIFEST))
        if entry.get("kind") == "Deployment":
            spec = as_object(json_field(entry, "spec", "template", "spec"), "spec.template.spec")
            spec["affinity"] = {
                "nodeAffinity": {
                    "preferredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "weight": 100,
                            "preference": {
                                "matchExpressions": [
                                    {"key": HOSTNAME_LABEL, "operator": "In", "values": [node]}
                                ]
                            },
                        }
                    ]
                }
            }
    return yaml.safe_dump_all(documents)


def apply_workload(lab: Lab, experiment: Experiment) -> None:
    if experiment.target != KERNEL_LOG_GPU:
        kubectl(lab, ["apply", "-f", str(WORKLOAD_MANIFEST)])
        return
    with tempfile.TemporaryDirectory() as directory:
        manifest = Path(directory) / "workload.yaml"
        manifest.write_text(kernel_log_manifest(kernel_log_worker(lab)))
        kubectl(lab, ["apply", "-f", str(manifest)])


def start_workload(lab: Lab, experiment: Experiment, progress: Progress) -> Workload:
    progress.namespace_requested = True
    apply_workload(lab, experiment)
    try:
        kubectl(
            lab,
            [
                "rollout",
                "status",
                f"deployment/{WORKLOAD_DEPLOYMENT}",
                "-n",
                WORKLOAD_NAMESPACE,
                f"--timeout={WORKLOAD_WAIT_SECONDS}s",
            ],
        )
    except CommandError as error:
        raise ExperimentFailedError(
            f"the workload did not run within {WORKLOAD_WAIT_SECONDS}s: {error}"
        ) from error
    pods = [pod for pod in workload_pods(lab) if pod_running(pod)]
    if len(pods) != 1:
        raise ExperimentFailedError(
            f"expected one running workload pod, found {[item_name(p) for p in pods]}"
        )
    gpu = pod_gpu(lab, pods[0])
    workload = Workload(node=gpu.node, gpu=gpu.gpu, uid=pod_uid(pods[0]))
    if experiment.target == KERNEL_LOG_GPU and workload.node != kernel_log_worker(lab):
        raise ExperimentFailedError(
            f"the workload started on {workload.node}, not on {kernel_log_worker(lab)}, "
            "the worker that reads the kernel log, so an Xid would not reach NVSentinel"
        )
    return workload


def fault_targets(lab: Lab, experiment: Experiment, workload: Workload) -> tuple[Target, ...]:
    if experiment.target in SINGLE_GPU_TARGETS:
        return (Target(node=workload.node, gpu=workload.gpu),)
    if experiment.target == ALL_WORKERS:
        return tuple(Target(node=name, gpu=0) for name in worker_names(lab))
    return ()


def condition_true(node: JsonObject, condition: str) -> bool:
    conditions = as_list(json_field(node, "status", "conditions"), "status.conditions")
    for entry in (as_object(item, "status.conditions[]") for item in conditions):
        if entry.get("type") == condition:
            return entry.get("status") == "True"
    return False


def node_named(items: list[JsonObject], name: str) -> JsonObject:
    for node in items:
        if item_name(node) == name:
            return node
    raise ExperimentFailedError(f"node {name} is gone")


def gpu_alerts_active(lab: Lab) -> list[str]:
    return [
        f"{rule.get('name')} is {rule.get('state')}"
        for rule in our_rules(lab)
        if str(rule.get("name")).startswith(GPU_ALERT_PREFIX) and rule.get("state") != QUIET_STATE
    ]


def check_cordons(expect: Expect, allowed: set[str], items: list[JsonObject], when: str) -> None:
    cordoned_nodes = sorted(item_name(node) for node in items if cordoned(node))
    if isinstance(expect.cordoned, str):
        stray = [name for name in cordoned_nodes if name not in allowed]
        if stray:
            raise ExperimentFailedError(
                f"{when}: nodes {stray} are cordoned, but only {sorted(allowed)} may be"
            )
    elif len(cordoned_nodes) > expect.cordoned:
        raise ExperimentFailedError(
            f"{when}: {len(cordoned_nodes)} nodes are cordoned {cordoned_nodes}, "
            f"expected at most {expect.cordoned}"
        )


def check_invariants(
    lab: Lab, run: Run, items: list[JsonObject], pods: list[JsonObject], elapsed: float
) -> None:
    # What must hold at every moment from the injection until the end of the measurement.
    expect = run.experiment.expect
    when = f"after {elapsed:.0f}s"
    allowed = {target.node for target in run.targets}
    check_cordons(expect, allowed, items, when)
    with_condition = allowed if expect.condition is not None else set()
    faulty = {
        item_name(node): fault_conditions(node)
        for node in items
        if fault_conditions(node) and item_name(node) not in with_condition
    }
    if faulty:
        raise ExperimentFailedError(f"{when}: nodes have fault conditions that were not expected: {faulty}")
    if expect.workload_moves is False and run.workload.uid not in {pod_uid(pod) for pod in pods}:
        raise ExperimentFailedError(f"{when}: the workload pod was removed, expected it to stay")
    if expect.no_gpu_blame:
        active = gpu_alerts_active(lab)
        if active:
            raise ExperimentFailedError(f"{when}: a Gpu* alert is not quiet: {active}")


def moved(lab: Lab, pods: list[JsonObject], workload: Workload) -> bool:
    candidates = [
        pod
        for pod in pods
        if pod_uid(pod) != workload.uid
        and pod_running(pod)
        and pod_node(pod) != workload.node
        and has_gpu_claim(pod)
    ]
    return any(pod_gpu(lab, pod).node != workload.node for pod in candidates)


def reached(lab: Lab, run: Run, items: list[JsonObject], pods: list[JsonObject]) -> dict[str, bool]:
    expect = run.experiment.expect
    holds: dict[str, bool] = {}
    if expect.condition is not None:
        holds["detected"] = all(
            condition_true(node_named(items, target.node), expect.condition) for target in run.targets
        )
    if isinstance(expect.cordoned, str):
        holds["cordoned"] = cordoned(node_named(items, run.targets[0].node))
    elif expect.cordoned > 0:
        holds["cordoned"] = sum(1 for node in items if cordoned(node)) == expect.cordoned
    if expect.workload_moves is True:
        holds["drained"] = run.workload.uid not in {pod_uid(pod) for pod in pods}
        holds["moved"] = moved(lab, pods, run.workload)
    if expect.workload_moves is None:
        holds["survived"] = any(
            pod_running(pod) and not cordoned(node_named(items, pod_node(pod))) for pod in pods
        )
    if expect.breaker_tripped:
        holds["breaker"] = breaker_status(lab) == BREAKER_TRIPPED_STATUS
    if expect.pod_waiting:
        holds["waiting"] = bool(waiting_reasons(pods) & set(expect.pod_waiting))
    return holds


def watch(lab: Lab, run: Run, injected_at: float, progress: Progress) -> None:
    expect = run.experiment.expect
    timeouts = run.experiment.timeouts
    quiet_needed = not isinstance(expect.cordoned, str) or expect.workload_moves is not True
    while True:
        items = nodes(lab)
        pods = workload_pods(lab)
        elapsed = time.monotonic() - injected_at
        check_invariants(lab, run, items, pods, elapsed)
        holds = reached(lab, run, items, pods)
        for step, hold in holds.items():
            if hold and step not in progress.times:
                progress.times[step] = round(elapsed, 1)
                say(f"{step:<10} {elapsed:.1f}s")
        # "survived" must hold at the end, not only once.
        missing = [
            step
            for step, hold in holds.items()
            if step not in progress.times or (step == "survived" and not hold)
        ]
        if not missing and (
            not quiet_needed or elapsed >= max(progress.times.values(), default=0.0) + timeouts.drain
        ):
            return
        if elapsed > timeouts.detect:
            late = [step for step in missing if step not in ("drained", "moved")]
            if late:
                raise ExperimentFailedError(
                    f"{late} not seen within {timeouts.detect}s of the injection; "
                    f"expected condition {expect.condition}"
                )
        anchor = progress.times.get("cordoned", progress.times.get("detected"))
        if anchor is not None and elapsed > anchor + timeouts.drain:
            late = [step for step in missing if step in ("drained", "moved")]
            if late:
                raise ExperimentFailedError(f"{late} not seen within {timeouts.drain}s of {anchor}s")
        time.sleep(POLL_SECONDS)


def alerts_firing(lab: Lab, names: tuple[str, ...]) -> list[str]:
    rules = our_rules(lab)
    unknown = [name for name in names if not any(rule.get("name") == name for rule in rules)]
    if unknown:
        raise ExperimentFailedError(
            f"expected alerts {unknown} are not alerts of ours, see manifests/alerts-*.yaml"
        )
    return [
        name for name in names if any(r.get("name") == name and r.get("state") == "firing" for r in rules)
    ]


def wait_for_alerts(lab: Lab, run: Run, injected_at: float) -> None:
    names = run.experiment.expect.alerts
    if not names:
        say(f"{'alerts':<10} not checked")
        return
    detect = run.experiment.timeouts.detect
    deadline = time.monotonic() + detect
    while True:
        check_invariants(lab, run, nodes(lab), workload_pods(lab), time.monotonic() - injected_at)
        firing = alerts_firing(lab, names)
        if len(firing) == len(names):
            say(f"{'alerts':<10} firing: {list(names)}")
            return
        if time.monotonic() >= deadline:
            raise ExperimentFailedError(
                f"alerts {[n for n in names if n not in firing]} not firing {detect}s "
                "after the experiment reached its expected state"
            )
        time.sleep(POLL_SECONDS)


def run_steps(lab: Lab, targets: tuple[Target, ...], steps: tuple[Step, ...]) -> None:
    for step in steps:
        run_step(lab, step, targets)


def observe_quiet(lab: Lab, run: Run, observe_seconds: int) -> None:
    if not quiet_baseline(lab, SETTLE_QUIET_SECONDS, SETTLE_MAX_SECONDS, observe_seconds):
        raise ExperimentFailedError(f"the quiet baseline of {observe_seconds}s failed, see the lines above")
    check_invariants(lab, run, nodes(lab), workload_pods(lab), float(observe_seconds))


def measure(lab: Lab, experiment: Experiment, progress: Progress) -> None:
    workload = start_workload(lab, experiment, progress)
    targets = fault_targets(lab, experiment, workload)
    progress.targets = targets
    run = Run(experiment=experiment, workload=workload, targets=targets)
    say(f"{'workload':<10} {workload.node} gpu {workload.gpu}")
    say(f"{'target':<10} {[(target.node, target.gpu) for target in targets]}")
    if experiment.observe is not None:
        observe_quiet(lab, run, experiment.observe)
        progress.measured = True
        return
    progress.injecting = True
    run_steps(lab, targets, experiment.inject)
    injected_at = time.monotonic()
    say(f"{'injected':<10} {list(experiment.inject)}")
    watch(lab, run, injected_at, progress)
    wait_for_alerts(lab, run, injected_at)
    progress.measured = True


def recovered(lab: Lab) -> bool:
    return not any(cordoned(node) or fault_conditions(node) for node in nodes(lab))


def recover(lab: Lab, experiment: Experiment, targets: tuple[Target, ...], progress: Progress) -> None:
    started = time.monotonic()
    run_steps(lab, targets, experiment.recover)
    while not recovered(lab):
        if time.monotonic() - started > experiment.timeouts.recover:
            raise ExperimentFailedError(
                f"a node is still cordoned or has a Gpu*/SysLog* condition "
                f"{experiment.timeouts.recover}s after the recover steps"
            )
        time.sleep(POLL_SECONDS)
    progress.times["recovered"] = round(time.monotonic() - started, 1)
    say(f"{'recovered':<10} {progress.times['recovered']:.1f}s")


def finish(lab: Lab, experiment: Experiment, progress: Progress, run_dir: Path) -> Result:
    logs = run_dir / f"{experiment.id}-logs"
    failed = bool(progress.problems) or not progress.measured
    if not progress.measured and not progress.problems:
        progress.problems.append("experiment: stopped by an unexpected error, see the traceback")
    if failed:
        save_state(lab, logs, progress)
    if progress.injecting:
        try:
            recover(lab, experiment, progress.targets, progress)
        except LabError as error:
            progress.problems.append(f"recovery failed, the fault may still be injected: {error}")
    if progress.namespace_requested:
        try:
            delete_namespace(lab, WORKLOAD_NAMESPACE)
        except CommandError as error:
            progress.problems.append(f"deleting namespace {WORKLOAD_NAMESPACE} failed: {error}")
    try:
        wait_until_ok(check_healthy, lab)
        say(f"{'healthy':<10} end ok")
    except CheckFailedError as error:
        progress.problems.append(f"healthy end: {error}")
    if progress.problems:
        if not progress.state_saved:
            save_state(lab, logs, progress)
        save_logs(lab, logs, progress)
    failure = " | ".join(progress.problems) if progress.problems else None
    result = Result(
        id=experiment.id,
        name=experiment.name,
        passed=failure is None,
        failure=failure,
        times=dict(progress.times),
    )
    write_result(lab, experiment, progress, result, run_dir)
    say("PASS" if result.passed else f"FAIL {failure}")
    return result


def require_healthy_start(lab: Lab) -> None:
    try:
        check_healthy(lab)
        require_no_namespace(lab, WORKLOAD_NAMESPACE)
    except (CheckFailedError, CommandError, NamespaceExistsError) as error:
        raise HealthyStartError(f"the cluster is not healthy, nothing was changed: {error}") from error


def run_one(lab: Lab, experiment: Experiment, on: tuple[str, ...], run_dir: Path) -> Result:
    say(f"== experiment {experiment.id}: {experiment.name}")
    require_healthy_start(lab)
    say(f"{'healthy':<10} start ok")
    progress = Progress(started=datetime.now(UTC), modules=on)
    try:
        measure(lab, experiment, progress)
    except LabError as error:
        progress.problems.append(f"experiment: {error}")
    except KeyboardInterrupt:
        progress.problems.append("experiment: interrupted by Ctrl-C")
        raise
    finally:
        result = finish(lab, experiment, progress, run_dir)
    return result


def run_experiments(ids: list[str]) -> bool:
    experiments = [load_experiment(experiment_id) for experiment_id in ids]
    lab = find_lab()
    on = modules_on(lab)
    for experiment in experiments:
        require_runnable(lab, experiment, on)
    run_dir = RESULTS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    results: list[Result] = []
    refused: str | None = None
    for experiment in experiments:
        try:
            results.append(run_one(lab, experiment, on, run_dir))
        except HealthyStartError as error:
            refused = str(error)
            break
    if results:
        print_table(results)
    if refused is not None:
        raise HealthyStartError(refused)
    return all(result.passed for result in results)
