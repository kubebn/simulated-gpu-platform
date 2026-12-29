import json
import re
import time
from dataclasses import dataclass, field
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
)
from lab.checks_alerts import MODULE_NAMESPACES, check_quiet, namespace_exists, our_rules
from lab.checks_gpu import allocated_devices
from lab.checks_health import (
    HEALTH_CHECKS,
    NODE_HEALTH_RESOURCE,
    cordoned,
    fault_conditions,
    nvsentinel_pods,
)
from lab.checks_mokka import MOKKA_CONTAINER, MOKKA_NAMESPACE
from lab.checks_monitoring import MONITORING_NAMESPACE, wait_until_ok
from lab.cluster import NVSENTINEL_NAMESPACE, tool_env
from lab.command import CommandError, run_command
from lab.inject import mokka_pod_name, run_ctl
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
from lab.scenario import MODULE_NAMES, REPO_ROOT, LabError

EXPERIMENTS = REPO_ROOT / "experiments"
RESULTS = REPO_ROOT / "results"
WORKLOAD_MANIFEST = REPO_ROOT / "manifests" / "workload.yaml"
WORKLOAD_NAMESPACE = "workload"
WORKLOAD_DEPLOYMENT = "trainer"
WORKLOAD_WAIT_SECONDS = 180
ID_PATTERN = re.compile(r"[0-9]{2}")
GPU_DEVICE = re.compile(r"gpu-([0-9]+)")
SUPPORTED_TARGET = "workload-gpu"
CORDONED_VALUES = ("target", "none")
# The modules the runner can detect in a cluster, like the checks do: by the namespace they install.
DETECTABLE_MODULES: dict[str, str] = {**MODULE_NAMESPACES, "monitoring": MONITORING_NAMESPACE}
POLL_SECONDS = 1
STEPS = ("detected", "cordoned", "drained", "moved")
EXPERIMENT_KEYS = {"id", "name", "scenario", "needs", "target", "inject", "expect", "recover", "timeouts"}
EXPECT_KEYS = {"condition", "cordoned", "workload_moves", "alerts"}
TIMEOUT_KEYS = {"detect", "drain", "recover"}


class ExperimentFileError(LabError):
    pass


class UnsupportedCordonedError(ExperimentFileError):
    pass


class UnknownExperimentError(LabError):
    pass


class ScenarioMismatchError(LabError):
    pass


class ModuleOffError(LabError):
    pass


class HealthyStartError(LabError):
    pass


class ExperimentFailedError(LabError):
    pass


@dataclass(frozen=True)
class Expect:
    condition: str
    cordoned: str
    workload_moves: bool
    alerts: tuple[str, ...]


@dataclass(frozen=True)
class Timeouts:
    detect: int
    drain: int
    recover: int


@dataclass(frozen=True)
class Experiment:
    id: str
    name: str
    scenario: str
    needs: tuple[str, ...]
    target: str
    inject: tuple[str, ...]
    expect: Expect
    recover: tuple[str, ...]
    timeouts: Timeouts


@dataclass(frozen=True)
class Target:
    node: str
    gpu: int


@dataclass(frozen=True)
class Result:
    id: str
    name: str
    passed: bool
    failure: str | None
    times: dict[str, float]


@dataclass
class Progress:
    started: datetime
    modules: tuple[str, ...]
    target: Target | None = None
    namespace_requested: bool = False
    injecting: bool = False
    measured: bool = False
    state_saved: bool = False
    times: dict[str, float] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def say(text: str) -> None:
    print(text, flush=True)


def keys_of(value: object, keys: set[str], where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ExperimentFileError(f"{where}: expected a mapping, got {value!r}")
    unknown = sorted(str(name) for name in value if name not in keys)
    missing = sorted(keys - set(value))
    if unknown or missing:
        raise ExperimentFileError(
            f"{where}: unknown keys {unknown}, missing keys {missing}; allowed: {sorted(keys)}"
        )
    return value


def text_of(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise ExperimentFileError(f"{where}: must be a string, got {value!r}")
    return value


def seconds_of(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExperimentFileError(f"{where}: must be a whole number of seconds above 0, got {value!r}")
    return value


def texts_of(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ExperimentFileError(f"{where}: must be a list, got {value!r}")
    return tuple(text_of(item, f"{where}[]") for item in value)


def steps_of(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ExperimentFileError(f"{where}: must be a list with at least one step, got {value!r}")
    return tuple(text_of(keys_of(item, {"ctl"}, f"{where}[]")["ctl"], f"{where}[].ctl") for item in value)


def cordoned_of(value: object, where: str) -> str:
    if value not in CORDONED_VALUES:
        raise UnsupportedCordonedError(
            f"{where}: {value!r} is not supported yet; use one of {list(CORDONED_VALUES)}"
        )
    return str(value)


def expect_of(value: object, where: str) -> Expect:
    data = keys_of(value, EXPECT_KEYS, where)
    moves = data["workload_moves"]
    if not isinstance(moves, bool):
        raise ExperimentFileError(f"{where}.workload_moves: must be true or false, got {moves!r}")
    return Expect(
        condition=text_of(data["condition"], f"{where}.condition"),
        cordoned=cordoned_of(data["cordoned"], f"{where}.cordoned"),
        workload_moves=moves,
        alerts=texts_of(data["alerts"], f"{where}.alerts"),
    )


def timeouts_of(value: object, where: str) -> Timeouts:
    data = keys_of(value, TIMEOUT_KEYS, where)
    return Timeouts(
        detect=seconds_of(data["detect"], f"{where}.detect"),
        drain=seconds_of(data["drain"], f"{where}.drain"),
        recover=seconds_of(data["recover"], f"{where}.recover"),
    )


def experiment_file(experiment_id: str) -> Path:
    if ID_PATTERN.fullmatch(experiment_id) is None:
        raise UnknownExperimentError(f"experiment id {experiment_id!r} must be two digits, like 01")
    files = sorted(EXPERIMENTS.glob(f"{experiment_id}-*.yaml"))
    if len(files) != 1:
        raise UnknownExperimentError(
            f"expected exactly one file {EXPERIMENTS}/{experiment_id}-*.yaml, found {[f.name for f in files]}"
        )
    return files[0]


def load_experiment(experiment_id: str) -> Experiment:
    path = experiment_file(experiment_id)
    data = keys_of(yaml.safe_load(path.read_text()), EXPERIMENT_KEYS, str(path))
    needs = texts_of(data["needs"], f"{path}: needs")
    unknown = [name for name in needs if name not in MODULE_NAMES]
    if unknown:
        raise ExperimentFileError(f"{path}: needs has unknown modules {unknown}; known: {list(MODULE_NAMES)}")
    undetectable = [name for name in needs if name not in DETECTABLE_MODULES]
    if undetectable:
        raise ExperimentFileError(
            f"{path}: cannot tell whether modules {undetectable} are on; "
            f"supported: {list(DETECTABLE_MODULES)}"
        )
    target = text_of(data["target"], f"{path}: target")
    if target != SUPPORTED_TARGET:
        raise ExperimentFileError(f"{path}: target {target!r} is not supported yet; use {SUPPORTED_TARGET!r}")
    experiment = Experiment(
        id=text_of(data["id"], f"{path}: id"),
        name=text_of(data["name"], f"{path}: name"),
        scenario=text_of(data["scenario"], f"{path}: scenario"),
        needs=needs,
        target=target,
        inject=steps_of(data["inject"], f"{path}: inject"),
        expect=expect_of(data["expect"], f"{path}: expect"),
        recover=steps_of(data["recover"], f"{path}: recover"),
        timeouts=timeouts_of(data["timeouts"], f"{path}: timeouts"),
    )
    if experiment.id != experiment_id:
        raise ExperimentFileError(
            f"{path}: id {experiment.id!r} does not match the file name, which says {experiment_id!r}"
        )
    return experiment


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
    if experiment.expect.alerts and "monitoring" not in on:
        raise ModuleOffError(
            f"experiment {experiment.id} expects alerts {list(experiment.expect.alerts)}, "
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


def start_workload(lab: Lab, progress: Progress) -> tuple[Target, str]:
    progress.namespace_requested = True
    kubectl(lab, ["apply", "-f", str(WORKLOAD_MANIFEST)])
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
    return pod_gpu(lab, pods[0]), pod_uid(pods[0])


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


def require_others_untouched(items: list[JsonObject], target: str, elapsed: float) -> None:
    for node in items:
        if item_name(node) != target and (cordoned(node) or fault_conditions(node)):
            raise ExperimentFailedError(
                f"node {item_name(node)} is not the target {target}, but after {elapsed:.0f}s it is "
                f"cordoned={cordoned(node)} with fault conditions {fault_conditions(node)}"
            )


def required_steps(expect: Expect) -> list[str]:
    steps = ["detected"]
    if expect.cordoned == "target":
        steps.append("cordoned")
    if expect.workload_moves:
        steps += ["drained", "moved"]
    return steps


def moved(lab: Lab, pods: list[JsonObject], target: Target, old_uid: str) -> bool:
    candidates = [
        pod
        for pod in pods
        if pod_uid(pod) != old_uid
        and pod_running(pod)
        and pod_node(pod) != target.node
        and has_gpu_claim(pod)
    ]
    return any(pod_gpu(lab, pod).node != target.node for pod in candidates)


def watch(lab: Lab, experiment: Experiment, target: Target, old_uid: str, progress: Progress) -> None:
    expect = experiment.expect
    timeouts = experiment.timeouts
    required = required_steps(expect)
    quiet_needed = expect.cordoned == "none" or not expect.workload_moves
    injected_at = time.monotonic()
    while True:
        items = nodes(lab)
        pods = workload_pods(lab)
        elapsed = time.monotonic() - injected_at
        require_others_untouched(items, target.node, elapsed)
        node = node_named(items, target.node)
        old_gone = old_uid not in {pod_uid(pod) for pod in pods}
        holds = {
            "detected": condition_true(node, expect.condition),
            "cordoned": cordoned(node),
            "drained": old_gone,
        }
        for step, reached in holds.items():
            if reached and step not in progress.times:
                progress.times[step] = round(elapsed, 1)
                say(f"{step:<10} {elapsed:.1f}s")
        if "moved" not in progress.times and moved(lab, pods, target, old_uid):
            progress.times["moved"] = round(elapsed, 1)
            say(f"{'moved':<10} {elapsed:.1f}s")
        if expect.cordoned == "none" and cordoned(node):
            raise ExperimentFailedError(
                f"node {target.node} was cordoned after {elapsed:.0f}s, expected none"
            )
        if not expect.workload_moves and old_gone:
            raise ExperimentFailedError(
                f"the workload pod was removed after {elapsed:.0f}s, expected it to stay"
            )
        detected_at = progress.times.get("detected")
        if all(step in progress.times for step in required) and (
            not quiet_needed or (detected_at is not None and elapsed >= detected_at + timeouts.drain)
        ):
            return
        missing = [step for step in required if step not in progress.times]
        if elapsed > timeouts.detect:
            late = [step for step in missing if step in ("detected", "cordoned")]
            if late:
                raise ExperimentFailedError(
                    f"{late} not seen within {timeouts.detect}s of the injection; "
                    f"expected condition {expect.condition}"
                )
        anchor = progress.times.get("cordoned" if expect.cordoned == "target" else "detected")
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


def wait_for_alerts(lab: Lab, experiment: Experiment) -> None:
    names = experiment.expect.alerts
    if not names:
        say(f"{'alerts':<10} not checked")
        return
    deadline = time.monotonic() + experiment.timeouts.detect
    while True:
        firing = alerts_firing(lab, names)
        if len(firing) == len(names):
            say(f"{'alerts':<10} firing: {list(names)}")
            return
        if time.monotonic() >= deadline:
            raise ExperimentFailedError(
                f"alerts {[n for n in names if n not in firing]} not firing {experiment.timeouts.detect}s "
                "after the experiment reached its expected state"
            )
        time.sleep(POLL_SECONDS)


def run_steps(lab: Lab, target: Target, steps: tuple[str, ...]) -> None:
    for step in steps:
        run_ctl(lab, target.node, target.gpu, step)


def measure(lab: Lab, experiment: Experiment, progress: Progress) -> None:
    target, old_uid = start_workload(lab, progress)
    progress.target = target
    say(f"{'target':<10} {target.node} gpu {target.gpu}")
    progress.injecting = True
    run_steps(lab, target, experiment.inject)
    say(f"{'injected':<10} {list(experiment.inject)}")
    watch(lab, experiment, target, old_uid, progress)
    wait_for_alerts(lab, experiment)
    progress.measured = True


def recovered(lab: Lab, experiment: Experiment, target: Target) -> bool:
    node = node_named(nodes(lab), target.node)
    return not condition_true(node, experiment.expect.condition) and not cordoned(node)


def recover(lab: Lab, experiment: Experiment, target: Target, progress: Progress) -> None:
    started = time.monotonic()
    run_steps(lab, target, experiment.recover)
    while not recovered(lab, experiment, target):
        if time.monotonic() - started > experiment.timeouts.recover:
            raise ExperimentFailedError(
                f"node {target.node} still has condition {experiment.expect.condition} or is cordoned "
                f"{experiment.timeouts.recover}s after the recover steps"
            )
        time.sleep(POLL_SECONDS)
    progress.times["recovered"] = round(time.monotonic() - started, 1)
    say(f"{'recovered':<10} {progress.times['recovered']:.1f}s")


def helm_releases(lab: Lab) -> dict[str, str]:
    command = ["helm", "--kube-context", lab.context, "list", "--all-namespaces", "--output", "json"]
    releases = json.loads(run_command(command, tool_env(lab.scenario)))
    entries = [as_object(item, "helm list[]") for item in as_list(releases, "helm list")]
    return {
        f"{as_str(entry.get('namespace'), 'namespace')}/{as_str(entry.get('name'), 'name')}": as_str(
            entry.get("chart"), "chart"
        )
        for entry in entries
    }


def write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def save_state(lab: Lab, logs: Path, progress: Progress) -> None:
    progress.state_saved = True
    try:
        write_file(logs / "nodes.yaml", kubectl(lab, ["get", "nodes", "-o", "yaml"]))
        write_file(logs / "nodehealths.yaml", kubectl(lab, ["get", NODE_HEALTH_RESOURCE, "-o", "yaml"]))
    except CommandError as error:
        progress.problems.append(f"saving node state failed: {error}")


def save_logs(lab: Lab, logs: Path, progress: Progress) -> None:
    since = progress.started.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        write_file(logs / "events.yaml", kubectl(lab, ["get", "events", "--all-namespaces", "-o", "yaml"]))
        for pod in nvsentinel_pods(lab):
            arguments = ["logs", item_name(pod), "-n", NVSENTINEL_NAMESPACE, "--all-containers", "--prefix"]
            write_file(
                logs / f"nvsentinel-{item_name(pod)}.log", kubectl(lab, [*arguments, f"--since-time={since}"])
            )
        if progress.target is not None:
            pod_name = mokka_pod_name(lab, progress.target.node)
            arguments = ["logs", pod_name, "-n", MOKKA_NAMESPACE, "-c", MOKKA_CONTAINER]
            write_file(logs / f"mokka-{progress.target.node}.log", kubectl(lab, arguments))
    except (CommandError, LabError) as error:
        progress.problems.append(f"saving logs failed: {error}")


def finish(lab: Lab, experiment: Experiment, progress: Progress, run_dir: Path) -> Result:
    logs = run_dir / f"{experiment.id}-logs"
    failed = bool(progress.problems) or not progress.measured
    if not progress.measured and not progress.problems:
        progress.problems.append("experiment: stopped by an unexpected error, see the traceback")
    if failed:
        save_state(lab, logs, progress)
    if progress.injecting and progress.target is not None:
        try:
            recover(lab, experiment, progress.target, progress)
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


def write_result(lab: Lab, experiment: Experiment, progress: Progress, result: Result, run_dir: Path) -> None:
    target = progress.target
    document = {
        "id": experiment.id,
        "name": experiment.name,
        "scenario": experiment.scenario,
        "modules": list(progress.modules),
        "target": None if target is None else {"node": target.node, "gpu": target.gpu},
        "passed": result.passed,
        "failure": result.failure,
        "times": {name: result.times.get(name) for name in (*STEPS, "recovered")},
        "started": progress.started.isoformat(timespec="seconds"),
        "ended": datetime.now(UTC).isoformat(timespec="seconds"),
        "helm_releases": helm_releases(lab),
    }
    write_file(run_dir / f"{experiment.id}.json", json.dumps(document, indent=2) + "\n")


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


def format_time(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def print_table(results: list[Result]) -> None:
    say(f"{'id':<4} {'result':<7} " + " ".join(f"{name:>10}" for name in (*STEPS, "recovered")))
    for result in results:
        times = " ".join(f"{format_time(result.times.get(name)):>10}" for name in (*STEPS, "recovered"))
        say(f"{result.id:<4} {'PASS' if result.passed else 'FAIL':<7} {times}")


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
