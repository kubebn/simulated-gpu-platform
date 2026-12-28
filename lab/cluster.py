import dataclasses
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from lab.scenario import REPO_ROOT, LabError, Scenario, load_scenario, validate, without

SCENARIO_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")


class UnknownScenarioError(LabError):
    pass


class ClusterExistsError(LabError):
    pass


class CommandError(LabError):
    pass


class ClusterSetupError(LabError):
    pass


def scenario_config(scenario: str) -> Path:
    config = REPO_ROOT / "clusters" / f"{scenario}.yaml"
    if SCENARIO_PATTERN.fullmatch(scenario) is None or not config.is_file():
        raise UnknownScenarioError(f"unknown scenario {scenario!r}: {config} does not exist")
    return config


def kubeconfig_path(scenario: str) -> Path:
    return REPO_ROOT / ".kube" / f"{scenario}.config"


def run_command(command: list[str], env: Mapping[str, str]) -> str:
    # cwd is the repo root because the cluster configs and helmfile use repo-relative paths.
    result = subprocess.run(command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise CommandError(f"{' '.join(command)} exited with {result.returncode}:\n{output}")
    return result.stdout


def run_kind(args: list[str]) -> str:
    return run_command(["kind", *args], os.environ)


def tool_env(scenario: str) -> dict[str, str]:
    return {**os.environ, "KUBECONFIG": str(kubeconfig_path(scenario))}


def cluster_exists(scenario: str) -> bool:
    return scenario in run_kind(["get", "clusters"]).split()


def modules_state_values(scenario: Scenario) -> list[str]:
    args: list[str] = []
    for field in dataclasses.fields(scenario.modules):
        value = "true" if getattr(scenario.modules, field.name) else "false"
        args += ["--state-values-set", f"modules.{field.name}={value}"]
    return args


def install_and_wait(scenario: str, loaded: Scenario) -> None:
    env = tool_env(scenario)
    run_command(["helmfile", "--environment", scenario, *modules_state_values(loaded), "sync"], env)
    run_command(
        [
            "kubectl",
            "--context",
            f"kind-{scenario}",
            "wait",
            "--for=condition=Ready",
            "node",
            "--all",
            "--timeout=180s",
        ],
        env,
    )


def up(scenario: str, without_modules: tuple[str, ...]) -> None:
    config = scenario_config(scenario)
    loaded = without(load_scenario(scenario), without_modules)
    validate(loaded)
    if cluster_exists(scenario):
        raise ClusterExistsError(f"kind cluster {scenario!r} already exists; run 'down {scenario}' first")
    kubeconfig = kubeconfig_path(scenario)
    kubeconfig.parent.mkdir(exist_ok=True)
    run_kind(
        [
            "create",
            "cluster",
            "--name",
            scenario,
            "--config",
            str(config),
            "--kubeconfig",
            str(kubeconfig),
        ]
    )
    try:
        install_and_wait(scenario, loaded)
    except CommandError as error:
        raise ClusterSetupError(
            f"{error}\ncluster {scenario!r} is left running for debugging "
            f"(KUBECONFIG={kubeconfig}); remove it with: mise run down {scenario}"
        ) from error


def down(scenario: str) -> None:
    scenario_config(scenario)
    kubeconfig = kubeconfig_path(scenario)
    if cluster_exists(scenario):
        run_kind(["delete", "cluster", "--name", scenario, "--kubeconfig", str(kubeconfig)])
    kubeconfig.unlink(missing_ok=True)
