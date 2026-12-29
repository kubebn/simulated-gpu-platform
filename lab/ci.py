"""`mise run ci`: the whole test from a clean state, with teardown and a results file."""

import json
import os
import re
import subprocess
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal

from lab import checks, cluster
from lab.checking import pod_ready
from lab.command import CommandError, run_command
from lab.experiment import HealthyStartError, modules_on, require_runnable, run_one
from lab.experiment_file import EXPERIMENTS, load_experiment
from lab.kube import Lab, as_str, field, find_lab, item_name, kubectl, kubectl_json, list_items
from lab.measure import DiskSnapshot, MemoryReport, MemorySampler, disk_growth, read_disk
from lab.results import RESULTS, say, write_file
from lab.scenario import REPO_ROOT, LabError

SCENARIO = "hgx"
# Grafana's chart puts a hash of its Secret on the pod. The secret scan takes it for a key, and would fail the
# next run because of the evidence of this one.
SECRET_CHECKSUM = re.compile(r"^ *checksum/secret: \S+\n", re.MULTILINE)
CLUSTER_PREFIX = f"{SCENARIO}-"
CHECK_ORDER = (
    "core",
    "mokka",
    "gpu",
    "monitoring",
    "alerts",
    "dashboards",
    "health",
    "netpol",
    "dcgm-restart",
)
MEMORY_LIMIT_BYTES = 10 * 1024**3
SAMPLE_INTERVAL_SECONDS = 10.0
LOG_TAIL_LINES = "1000"
MISE_TOML = REPO_ROOT / "mise.toml"
GIB = 1024**3

Status = Literal["passed", "failed", "skipped"]


class PreconditionError(LabError):
    pass


class ToolsFileError(LabError):
    pass


class ResultsLinkError(LabError):
    pass


class StepSkippedError(LabError):
    pass


@dataclass(frozen=True)
class Outcome:
    name: str
    kind: str
    status: Status
    seconds: float
    failure: str | None


@dataclass
class Measured:
    disk_before: DiskSnapshot | None
    disk_after: DiskSnapshot | None
    memory: MemoryReport | None
    cluster_requested: bool


@dataclass(frozen=True)
class Start:
    when: datetime
    clock: float
    commit: str
    dirty: bool
    tools: dict[str, str]
    run_dir: Path


def elapsed(clock: float) -> float:
    return round(time.monotonic() - clock, 1)


def timed(outcomes: list[Outcome], name: str, kind: str, action: Callable[[], str | None]) -> Outcome:
    say(f"== ci {kind}: {name}")
    clock = time.monotonic()
    status: Status = "passed"
    failure: str | None = None
    try:
        failure = action()
    except StepSkippedError as error:
        status = "skipped"
        failure = str(error)
    except (LabError, OSError) as error:
        failure = str(error)
    except KeyboardInterrupt:
        outcomes.append(Outcome(name, kind, "failed", elapsed(clock), "interrupted by Ctrl-C"))
        raise
    if failure is not None and status == "passed":
        status = "failed"
    outcome = Outcome(name, kind, status, elapsed(clock), failure)
    outcomes.append(outcome)
    say(f"-- ci {kind} {name}: {status} in {outcome.seconds}s" + ("" if failure is None else f": {failure}"))
    return outcome


def skip(outcomes: list[Outcome], name: str, kind: str, reason: str) -> None:
    say(f"-- ci {kind} {name}: skipped: {reason}")
    outcomes.append(Outcome(name, kind, "skipped", 0.0, reason))


def run_docker_info() -> None:
    try:
        run_command(["docker", "info", "--format", "{{.ServerVersion}}"], os.environ)
    except (CommandError, FileNotFoundError) as error:
        raise PreconditionError(f"Docker is not reachable: {error}") from error


def require_preconditions() -> None:
    run_docker_info()
    problems: list[str] = []
    existing = cluster.run_kind(["get", "clusters"]).split()
    if existing:
        problems.append(f"kind clusters exist: {existing}")
    kubeconfig = cluster.kubeconfig_path(SCENARIO)
    if kubeconfig.exists():
        problems.append(f"{kubeconfig} exists")
    if problems:
        raise PreconditionError(
            "ci needs a clean machine and deletes only what it creates; " + "; ".join(problems) + f". "
            f"Remove them yourself first, for example: mise run down {SCENARIO}"
        )


def read_tools() -> dict[str, str]:
    tools = tomllib.loads(MISE_TOML.read_text()).get("tools")
    if not isinstance(tools, dict) or not all(isinstance(version, str) for version in tools.values()):
        raise ToolsFileError(f"{MISE_TOML}: [tools] must map tool names to version strings, got {tools!r}")
    return {name: str(version) for name, version in tools.items()}


def point_latest(run_dir: Path) -> None:
    link = RESULTS / "latest"
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        raise ResultsLinkError(f"{link} exists and is not a symlink; move it away")
    link.symlink_to(run_dir.name)


def begin() -> Start:
    when = datetime.now(UTC)
    clock = time.monotonic()
    git = ["git", "rev-parse", "HEAD"]
    commit = run_command(git, os.environ).strip()
    dirty = bool(run_command(["git", "status", "--porcelain"], os.environ).strip())
    run_dir = RESULTS / when.strftime("%Y%m%dT%H%M%SZ")
    run_dir.mkdir(parents=True, exist_ok=False)
    point_latest(run_dir)
    return Start(when, clock, commit, dirty, read_tools(), run_dir)


def mise_task(arguments: list[str]) -> str | None:
    command = ["mise", "run", *arguments]
    code = subprocess.run(command, cwd=REPO_ROOT, check=False).returncode
    return None if code == 0 else f"{' '.join(command)} exited with {code}"


def run_check(name: str) -> str | None:
    return None if checks.run(name) else "failed, see the output above"


def without_secret_checksum(text: str) -> str:
    return SECRET_CHECKSUM.sub("", text)


def collect_evidence(lab: Lab, directory: Path) -> list[str]:
    problems: list[str] = []
    documents = {
        "events.yaml": ["get", "events", "--all-namespaces", "-o", "yaml"],
        "pods.yaml": ["get", "pods", "--all-namespaces", "-o", "yaml"],
        "nodes.yaml": ["get", "nodes", "-o", "yaml"],
    }
    for filename, arguments in documents.items():
        try:
            write_file(directory / filename, without_secret_checksum(kubectl(lab, arguments)))
        except CommandError as error:
            problems.append(f"{filename}: {error}")
    return problems


def pod_log(lab: Lab, namespace: str, name: str) -> str:
    arguments = ["logs", name, "-n", namespace, "--all-containers", "--prefix", f"--tail={LOG_TAIL_LINES}"]
    try:
        return kubectl(lab, arguments)
    except CommandError as error:
        # A pod that never started has no log; the reason is the evidence.
        return f"no log: {error}\n"


def not_ready_pods(lab: Lab) -> list[tuple[str, str]]:
    pods = list_items(kubectl_json(lab, ["get", "pods", "--all-namespaces"]))
    return [
        (as_str(field(pod, "metadata", "namespace"), "metadata.namespace"), item_name(pod))
        for pod in pods
        if field(pod, "status", "phase") != "Succeeded" and not pod_ready(pod)
    ]


def save_evidence(directory: Path) -> str | None:
    lab = Lab(SCENARIO)
    problems = collect_evidence(lab, directory)
    try:
        for namespace, name in not_ready_pods(lab):
            write_file(directory / "logs" / f"{namespace}-{name}.log", pod_log(lab, namespace, name))
    except CommandError as error:
        problems.append(f"logs of pods that are not ready: {error}")
    return "; ".join(problems) if problems else None


def save_evidence_step(outcomes: list[Outcome], run_dir: Path, name: str) -> None:
    directory = run_dir / "evidence" / name
    timed(outcomes, f"evidence {name}", "evidence", partial(save_evidence, directory))


def run_one_check(outcomes: list[Outcome], run_dir: Path, name: str) -> None:
    if timed(outcomes, name, "check", partial(run_check, name)).status == "failed":
        save_evidence_step(outcomes, run_dir, name)


def experiment_ids() -> list[str]:
    return sorted(path.name.split("-", 1)[0] for path in EXPERIMENTS.glob("*.yaml"))


def run_experiment(run_dir: Path, experiment_id: str) -> str | None:
    # run_one writes into run_dir, so the experiments land next to summary.json.
    experiment = load_experiment(experiment_id)
    lab = find_lab()
    on = modules_on(lab)
    require_runnable(lab, experiment, on)
    try:
        return run_one(lab, experiment, on, run_dir).failure
    except HealthyStartError as error:
        raise StepSkippedError(str(error)) from error


def run_experiments(outcomes: list[Outcome], run_dir: Path) -> None:
    ids = experiment_ids()
    if not ids:
        outcomes.append(Outcome("experiments", "experiment", "failed", 0.0, f"no *.yaml in {EXPERIMENTS}"))
        return
    for index, experiment_id in enumerate(ids):
        action = partial(run_experiment, run_dir, experiment_id)
        if timed(outcomes, experiment_id, "experiment", action).status == "skipped":
            save_evidence_step(outcomes, run_dir, experiment_id)
            for rest in ids[index + 1 :]:
                skip(outcomes, rest, "experiment", f"cluster not healthy at the start of {experiment_id}")
            return


def skip_all(outcomes: list[Outcome], reason: str) -> None:
    for name in CHECK_ORDER:
        skip(outcomes, name, "check", reason)
    for experiment_id in experiment_ids():
        skip(outcomes, experiment_id, "experiment", reason)


def build_and_test(
    outcomes: list[Outcome], measured: Measured, sampler: MemorySampler, run_dir: Path
) -> None:
    # These take seconds, so a failure stops the run before an hour of tests.
    for task in ("scan", "lint"):
        if timed(outcomes, task, "step", partial(mise_task, [task])).status == "failed":
            skip_all(outcomes, f"the {task} failed")
            return
    timed(outcomes, "disk before", "step", partial(read_disk_before, measured))
    sampler.start()
    if timed(outcomes, "build", "step", partial(build, measured)).status == "failed":
        save_evidence_step(outcomes, run_dir, "build")
        skip_all(outcomes, "the build failed")
        return
    for name in CHECK_ORDER:
        run_one_check(outcomes, run_dir, name)
    run_experiments(outcomes, run_dir)


def build(measured: Measured) -> str | None:
    # Set before the call: a build that fails or is interrupted still leaves a cluster that ci made.
    measured.cluster_requested = True
    return mise_task(["up", SCENARIO])


def read_disk_before(measured: Measured) -> None:
    measured.disk_before = read_disk()


def read_disk_after(measured: Measured) -> None:
    measured.disk_after = read_disk()


def stop_sampler(measured: Measured, sampler: MemorySampler) -> str | None:
    measured.memory = sampler.stop()
    report = measured.memory
    if report.peak_bytes is None:
        return f"no memory sample of {CLUSTER_PREFIX}* containers succeeded; errors: {list(report.errors)}"
    if report.peak_bytes > MEMORY_LIMIT_BYTES:
        return (
            f"peak memory {report.peak_bytes / GIB:.2f} GiB is over the limit "
            f"of {MEMORY_LIMIT_BYTES / GIB:.0f} GiB"
        )
    return None


def tear_down() -> str | None:
    cluster.down(SCENARIO)
    return None


def verify_clean() -> str | None:
    problems: list[str] = []
    existing = cluster.run_kind(["get", "clusters"]).split()
    if existing:
        problems.append(f"kind clusters left: {existing}")
    kubeconfig = cluster.kubeconfig_path(SCENARIO)
    if kubeconfig.exists():
        problems.append(f"{kubeconfig} left")
    return "; ".join(problems) if problems else None


def wrap_up(outcomes: list[Outcome], measured: Measured, sampler: MemorySampler) -> None:
    """Runs always, also after a failure and Ctrl-C, and deletes only the cluster ci created."""
    if sampler.thread.is_alive():
        timed(outcomes, "memory", "step", partial(stop_sampler, measured, sampler))
    if measured.cluster_requested:
        timed(outcomes, "teardown", "step", tear_down)
    else:
        skip(outcomes, "teardown", "step", "ci created no cluster")
    timed(outcomes, "disk after", "step", partial(read_disk_after, measured))
    timed(outcomes, "nothing left", "step", verify_clean)


def kind_documents(outcomes: list[Outcome], kind: str) -> list[dict[str, object]]:
    return [
        {"name": o.name, "status": o.status, "seconds": o.seconds, "failure": o.failure}
        for o in outcomes
        if o.kind == kind
    ]


def memory_document(report: MemoryReport | None) -> dict[str, object]:
    if report is None:
        return {"peak_bytes": None, "error": "the sampler was never stopped"}
    return {
        "peak_bytes": report.peak_bytes,
        "peak_gib": None if report.peak_bytes is None else round(report.peak_bytes / GIB, 3),
        "peak_at": None if report.peak_at is None else report.peak_at.isoformat(timespec="seconds"),
        "limit_gib": MEMORY_LIMIT_BYTES // GIB,
        "samples": report.samples,
        "interval_seconds": SAMPLE_INTERVAL_SECONDS,
        "errors": list(report.errors),
    }


def disk_document(measured: Measured) -> dict[str, object]:
    before = measured.disk_before
    after = measured.disk_after
    document: dict[str, object] = {
        "docker_before_bytes": None if before is None else before.docker_bytes,
        "docker_after_bytes": None if after is None else after.docker_bytes,
        "lab_cache_volume_before_bytes": None if before is None else before.cache_volume_bytes,
        "lab_cache_volume_after_bytes": None if after is None else after.cache_volume_bytes,
        "docker_growth_bytes": None,
    }
    if before is not None and after is not None:
        document["docker_growth_bytes"] = disk_growth(before, after)
    return document


def summary_document(
    start: Start, ended: datetime, outcomes: list[Outcome], measured: Measured
) -> dict[str, object]:
    failures = [f"{o.kind} {o.name}: {o.status}: {o.failure}" for o in outcomes if o.status != "passed"]
    return {
        "passed": not failures,
        "started": start.when.isoformat(timespec="seconds"),
        "ended": ended.isoformat(timespec="seconds"),
        "duration_seconds": elapsed(start.clock),
        "git": {"commit": start.commit, "dirty": start.dirty},
        "tools": start.tools,
        "steps": kind_documents(outcomes, "step"),
        "checks": kind_documents(outcomes, "check"),
        "experiments": kind_documents(outcomes, "experiment"),
        "evidence": kind_documents(outcomes, "evidence"),
        "memory": memory_document(measured.memory),
        "disk": disk_document(measured),
        "failures": failures,
    }


def format_gib(value: object) -> str:
    return "-" if not isinstance(value, int) else f"{value / GIB:+.2f} GiB"


def print_summary(document: dict[str, object], outcomes: list[Outcome], run_dir: Path) -> None:
    say(f"\n{'kind':<11} {'name':<16} {'result':<8} {'seconds':>8}  failure")
    for o in outcomes:
        say(f"{o.kind:<11} {o.name:<16} {o.status.upper():<8} {o.seconds:>8.1f}  {o.failure or ''}")
    memory = document["memory"]
    disk = document["disk"]
    if isinstance(memory, dict) and isinstance(disk, dict):
        say(f"peak memory {memory.get('peak_gib')} GiB at {memory.get('peak_at')}")
        say(f"memory sampling errors: {memory.get('errors')}")
        growth = disk.get("docker_growth_bytes")
        total = growth.get("total") if isinstance(growth, dict) else None
        say(f"docker disk growth {format_gib(total)}")
        say(f"lab-cache volume {disk.get('lab_cache_volume_after_bytes')} bytes")
    say(f"duration {document['duration_seconds']}s, summary {run_dir / 'summary.json'}")
    say("CI PASSED" if document["passed"] else "CI FAILED")


def run() -> bool:
    precondition_clock = time.monotonic()
    require_preconditions()
    start = begin()
    outcomes = [Outcome("preconditions", "step", "passed", elapsed(precondition_clock), None)]
    measured = Measured(disk_before=None, disk_after=None, memory=None, cluster_requested=False)
    sampler = MemorySampler(CLUSTER_PREFIX, SAMPLE_INTERVAL_SECONDS)
    try:
        build_and_test(outcomes, measured, sampler, start.run_dir)
    finally:
        wrap_up(outcomes, measured, sampler)
        document = summary_document(start, datetime.now(UTC), outcomes, measured)
        write_file(start.run_dir / "summary.json", json.dumps(document, indent=2) + "\n")
        print_summary(document, outcomes, start.run_dir)
    return document["passed"] is True
