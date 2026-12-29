import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from lab.checks_alerts import MODULE_NAMESPACES
from lab.checks_monitoring import MONITORING_NAMESPACE
from lab.cluster import MANIFESTS
from lab.inject import (
    UUID_PLACEHOLDER,
    Apply,
    Ctl,
    Delete,
    KernelLog,
    ResetBreaker,
    Scale,
    Step,
)
from lab.scenario import MODULE_NAMES, REPO_ROOT, LabError

EXPERIMENTS = REPO_ROOT / "experiments"
ID_PATTERN = re.compile(r"[0-9]{2}")
SCALE_PATTERN = re.compile(r"([a-z0-9-]+)/([a-z0-9-]+)=([0-9]+)")
# The modules the runner can detect in a cluster, like the checks do: by the namespace they install.
DETECTABLE_MODULES: dict[str, str] = {**MODULE_NAMESPACES, "monitoring": MONITORING_NAMESPACE}
WORKLOAD_GPU = "workload-gpu"
KERNEL_LOG_GPU = "kernel-log-gpu"
ALL_WORKERS = "all-workers"
NO_TARGET = "none"
TARGETS = (WORKLOAD_GPU, KERNEL_LOG_GPU, ALL_WORKERS, NO_TARGET)
SINGLE_GPU_TARGETS = (WORKLOAD_GPU, KERNEL_LOG_GPU)
GPU_TARGETS = (*SINGLE_GPU_TARGETS, ALL_WORKERS)
NONE_WORD = "none"
CORDONED_TARGET: Literal["target"] = "target"
EITHER_WORD = "either"
BREAKER_TRIPPED = "tripped"
XID_OPTION = "--xid"
GPU_OPTION = "--gpu"
REQUIRED_KEYS = {"id", "name", "scenario", "needs", "target", "inject", "expect", "recover", "timeouts"}
OPTIONAL_KEYS = {"observe"}
REQUIRED_EXPECT_KEYS = {"condition", "cordoned", "workload_moves", "alerts"}
OPTIONAL_EXPECT_KEYS = {"no_gpu_blame", "breaker", "pod_waiting"}
TIMEOUT_KEYS = {"detect", "drain", "recover"}
STEP_KEYS = ("ctl", "kernel_log", "scale", "apply", "delete", "reset_breaker")

Cordoned = Literal["target"] | int


class ExperimentFileError(LabError):
    pass


class UnknownExperimentError(LabError):
    pass


@dataclass(frozen=True)
class Expect:
    condition: str | None
    cordoned: Cordoned
    # None means either: the workload may stay or move, but must run on a node that is not cordoned.
    workload_moves: bool | None
    alerts: tuple[str, ...]
    no_gpu_blame: bool
    breaker_tripped: bool
    pod_waiting: tuple[str, ...]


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
    observe: int | None
    inject: tuple[Step, ...]
    expect: Expect
    recover: tuple[Step, ...]
    timeouts: Timeouts


def keys_of(value: object, required: set[str], optional: set[str], where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ExperimentFileError(f"{where}: expected a mapping, got {value!r}")
    unknown = sorted(str(name) for name in value if name not in required | optional)
    missing = sorted(required - set(value))
    if unknown or missing:
        raise ExperimentFileError(
            f"{where}: unknown keys {unknown}, missing keys {missing}; "
            f"required: {sorted(required)}, optional: {sorted(optional)}"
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


def manifest_of(value: object, where: str) -> Path:
    path = MANIFESTS / text_of(value, where)
    if not path.is_file():
        raise ExperimentFileError(f"{where}: {path} does not exist; give a file name in manifests/")
    return path


def scale_of(value: object, where: str) -> Scale:
    text = text_of(value, where)
    match = SCALE_PATTERN.fullmatch(text)
    if match is None:
        raise ExperimentFileError(f"{where}: {text!r} must look like namespace/deployment=replicas")
    return Scale(namespace=match.group(1), deployment=match.group(2), replicas=int(match.group(3)))


def kernel_log_of(value: object, where: str) -> KernelLog:
    line = text_of(value, where)
    if "{" in line.replace(UUID_PLACEHOLDER, "") or "}" in line.replace(UUID_PLACEHOLDER, ""):
        raise ExperimentFileError(f"{where}: {line!r} may only use the placeholder {UUID_PLACEHOLDER}")
    return KernelLog(line=line)


def ctl_of(value: object, where: str) -> Ctl:
    command = text_of(value, where)
    if not command.split():
        raise ExperimentFileError(f"{where}: the ctl command is empty")
    if GPU_OPTION in command.split():
        raise ExperimentFileError(f"{where}: {command!r} must not contain {GPU_OPTION}; the runner adds it")
    return Ctl(command=command)


def step_of(item: object, where: str) -> Step:
    if not isinstance(item, dict) or len(item) != 1:
        raise ExperimentFileError(
            f"{where}: a step is a mapping with exactly one of {list(STEP_KEYS)}, got {item!r}"
        )
    ((kind, value),) = item.items()
    here = f"{where}.{kind}"
    match kind:
        case "ctl":
            return ctl_of(value, here)
        case "kernel_log":
            return kernel_log_of(value, here)
        case "scale":
            return scale_of(value, here)
        case "apply":
            return Apply(manifest=manifest_of(value, here))
        case "delete":
            return Delete(manifest=manifest_of(value, here))
        case "reset_breaker":
            if value is not True:
                raise ExperimentFileError(f"{here}: must be true, got {value!r}")
            return ResetBreaker()
        case _:
            raise ExperimentFileError(f"{where}: unknown step {kind!r}; known: {list(STEP_KEYS)}")


def steps_of(value: object, where: str) -> tuple[Step, ...]:
    if not isinstance(value, list):
        raise ExperimentFileError(f"{where}: must be a list, got {value!r}")
    return tuple(step_of(item, f"{where}[]") for item in value)


def condition_of(value: object, where: str) -> str | None:
    name = text_of(value, where)
    return None if name == NONE_WORD else name


def cordoned_of(value: object, where: str) -> Cordoned:
    if value == CORDONED_TARGET:
        return CORDONED_TARGET
    if value == NONE_WORD:
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    raise ExperimentFileError(
        f"{where}: must be {CORDONED_TARGET}, {NONE_WORD} or a number above 0, got {value!r}"
    )


def moves_of(value: object, where: str) -> bool | None:
    if isinstance(value, bool):
        return value
    if value == EITHER_WORD:
        return None
    raise ExperimentFileError(f"{where}: must be true, false or {EITHER_WORD}, got {value!r}")


def true_of(value: object, where: str) -> bool:
    if value is not True:
        raise ExperimentFileError(f"{where}: must be true when given, got {value!r}")
    return True


def breaker_of(value: object, where: str) -> bool:
    if value != BREAKER_TRIPPED:
        raise ExperimentFileError(f"{where}: must be {BREAKER_TRIPPED} when given, got {value!r}")
    return True


def expect_of(value: object, where: str) -> Expect:
    data = keys_of(value, REQUIRED_EXPECT_KEYS, OPTIONAL_EXPECT_KEYS, where)
    return Expect(
        condition=condition_of(data["condition"], f"{where}.condition"),
        cordoned=cordoned_of(data["cordoned"], f"{where}.cordoned"),
        workload_moves=moves_of(data["workload_moves"], f"{where}.workload_moves"),
        alerts=texts_of(data["alerts"], f"{where}.alerts"),
        no_gpu_blame="no_gpu_blame" in data and true_of(data["no_gpu_blame"], f"{where}.no_gpu_blame"),
        breaker_tripped="breaker" in data and breaker_of(data["breaker"], f"{where}.breaker"),
        pod_waiting=texts_of(data["pod_waiting"], f"{where}.pod_waiting") if "pod_waiting" in data else (),
    )


def timeouts_of(value: object, where: str) -> Timeouts:
    data = keys_of(value, TIMEOUT_KEYS, set(), where)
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


def validate_steps(path: Path, experiment: Experiment) -> None:
    for step in (*experiment.inject, *experiment.recover):
        if isinstance(step, Ctl | KernelLog | ResetBreaker) and experiment.target not in GPU_TARGETS:
            raise ExperimentFileError(
                f"{path}: {step!r} needs a GPU, but the target is {experiment.target!r}"
            )
        if isinstance(step, KernelLog) and experiment.target != KERNEL_LOG_GPU:
            raise ExperimentFileError(f"{path}: {step!r} needs the target {KERNEL_LOG_GPU!r}")
        if (
            isinstance(step, Ctl)
            and XID_OPTION in step.command.split()
            and experiment.target != KERNEL_LOG_GPU
        ):
            raise ExperimentFileError(
                f"{path}: {step!r} writes an Xid to the kernel log; it needs the target {KERNEL_LOG_GPU!r}"
            )
    if experiment.observe is None:
        if not experiment.inject or not experiment.recover:
            raise ExperimentFileError(f"{path}: inject and recover need at least one step each")
    elif experiment.inject or experiment.recover:
        raise ExperimentFileError(f"{path}: with observe, inject and recover must be empty lists")


def validate_expect(path: Path, experiment: Experiment) -> None:
    expect = experiment.expect
    if experiment.target == NO_TARGET and (
        expect.condition is not None or expect.cordoned == CORDONED_TARGET
    ):
        raise ExperimentFileError(
            f"{path}: target {NO_TARGET!r} has no node for a condition or cordoned: target"
        )
    if expect.cordoned == CORDONED_TARGET and experiment.target not in SINGLE_GPU_TARGETS:
        raise ExperimentFileError(
            f"{path}: cordoned: target needs one of the targets {list(SINGLE_GPU_TARGETS)}"
        )
    if (
        expect.condition is not None
        and experiment.target == ALL_WORKERS
        and expect.cordoned == CORDONED_TARGET
    ):
        raise ExperimentFileError(f"{path}: cordoned: target does not fit the target {ALL_WORKERS!r}")
    if expect.no_gpu_blame and (expect.condition is not None or expect.cordoned != 0):
        raise ExperimentFileError(f"{path}: no_gpu_blame needs condition: none and cordoned: none")


def validate_needs(path: Path, needs: tuple[str, ...]) -> None:
    unknown = [name for name in needs if name not in MODULE_NAMES]
    if unknown:
        raise ExperimentFileError(f"{path}: needs has unknown modules {unknown}; known: {list(MODULE_NAMES)}")
    undetectable = [name for name in needs if name not in DETECTABLE_MODULES]
    if undetectable:
        raise ExperimentFileError(
            f"{path}: cannot tell whether modules {undetectable} are on; "
            f"supported: {list(DETECTABLE_MODULES)}"
        )


def load_experiment(experiment_id: str) -> Experiment:
    path = experiment_file(experiment_id)
    data = keys_of(yaml.safe_load(path.read_text()), REQUIRED_KEYS, OPTIONAL_KEYS, str(path))
    needs = texts_of(data["needs"], f"{path}: needs")
    validate_needs(path, needs)
    target = text_of(data["target"], f"{path}: target")
    if target not in TARGETS:
        raise ExperimentFileError(f"{path}: target {target!r} is unknown; use one of {list(TARGETS)}")
    experiment = Experiment(
        id=text_of(data["id"], f"{path}: id"),
        name=text_of(data["name"], f"{path}: name"),
        scenario=text_of(data["scenario"], f"{path}: scenario"),
        needs=needs,
        target=target,
        observe=seconds_of(data["observe"], f"{path}: observe") if "observe" in data else None,
        inject=steps_of(data["inject"], f"{path}: inject"),
        expect=expect_of(data["expect"], f"{path}: expect"),
        recover=steps_of(data["recover"], f"{path}: recover"),
        timeouts=timeouts_of(data["timeouts"], f"{path}: timeouts"),
    )
    if experiment.id != experiment_id:
        raise ExperimentFileError(
            f"{path}: id {experiment.id!r} does not match the file name, which says {experiment_id!r}"
        )
    validate_steps(path, experiment)
    validate_expect(path, experiment)
    return experiment
