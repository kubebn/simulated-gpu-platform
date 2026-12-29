import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lab.checks_health import NODE_HEALTH_RESOURCE, nvsentinel_pods
from lab.checks_mokka import MOKKA_CONTAINER, MOKKA_NAMESPACE
from lab.cluster import NVSENTINEL_NAMESPACE, tool_env
from lab.command import CommandError, run_command
from lab.experiment_file import Experiment
from lab.inject import Target, mokka_pod_name
from lab.kube import Lab, as_list, as_object, as_str, item_name, kubectl
from lab.scenario import REPO_ROOT, LabError

RESULTS = REPO_ROOT / "results"
STEPS = ("detected", "cordoned", "drained", "moved", "breaker", "waiting")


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
    targets: tuple[Target, ...] = ()
    namespace_requested: bool = False
    injecting: bool = False
    measured: bool = False
    state_saved: bool = False
    times: dict[str, float] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def say(text: str) -> None:
    print(text, flush=True)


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
        for target in progress.targets:
            pod_name = mokka_pod_name(lab, target.node)
            arguments = ["logs", pod_name, "-n", MOKKA_NAMESPACE, "-c", MOKKA_CONTAINER]
            write_file(logs / f"mokka-{target.node}.log", kubectl(lab, arguments))
    except (CommandError, LabError) as error:
        progress.problems.append(f"saving logs failed: {error}")


def write_result(lab: Lab, experiment: Experiment, progress: Progress, result: Result, run_dir: Path) -> None:
    document = {
        "id": experiment.id,
        "name": experiment.name,
        "scenario": experiment.scenario,
        "modules": list(progress.modules),
        "targets": [{"node": target.node, "gpu": target.gpu} for target in progress.targets],
        "passed": result.passed,
        "failure": result.failure,
        "times": {name: result.times.get(name) for name in (*STEPS, "recovered")},
        "started": progress.started.isoformat(timespec="seconds"),
        "ended": datetime.now(UTC).isoformat(timespec="seconds"),
        "helm_releases": helm_releases(lab),
    }
    write_file(run_dir / f"{experiment.id}.json", json.dumps(document, indent=2) + "\n")


def format_time(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def print_table(results: list[Result]) -> None:
    say(f"{'id':<4} {'result':<7} " + " ".join(f"{name:>10}" for name in (*STEPS, "recovered")))
    for result in results:
        times = " ".join(f"{format_time(result.times.get(name)):>10}" for name in (*STEPS, "recovered"))
        say(f"{result.id:<4} {'PASS' if result.passed else 'FAIL':<7} {times}")
