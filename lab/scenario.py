import dataclasses
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


class LabError(Exception):
    pass


class ScenarioFileError(LabError):
    pass


class UnknownModuleError(LabError):
    pass


class InvalidModulesError(LabError):
    pass


@dataclass(frozen=True)
class Modules:
    gpuDra: bool
    gpuPlugin: bool
    monitoring: bool
    health: bool
    nic: bool
    computeDomain: bool
    mig: bool


@dataclass(frozen=True)
class Scenario:
    profile: str
    gpusPerNode: int
    modules: Modules


MODULE_NAMES: tuple[str, ...] = tuple(field.name for field in dataclasses.fields(Modules))


def scenario_file(scenario: str) -> Path:
    return REPO_ROOT / "scenarios" / f"{scenario}.yaml"


def load_scenario(scenario: str) -> Scenario:
    path = scenario_file(scenario)
    if not path.is_file():
        raise ScenarioFileError(f"scenario file {path} does not exist")
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict) or set(data) != {"profile", "gpusPerNode", "modules"}:
        raise ScenarioFileError(
            f"{path}: expected a mapping with exactly the keys 'profile', 'gpusPerNode' and 'modules', "
            f"got {data!r}"
        )
    profile = data["profile"]
    if not isinstance(profile, str):
        raise ScenarioFileError(f"{path}: 'profile' must be a string, got {profile!r}")
    gpus_per_node = data["gpusPerNode"]
    # bool is a subclass of int, and true would pass for 1.
    if isinstance(gpus_per_node, bool) or not isinstance(gpus_per_node, int) or gpus_per_node < 1:
        raise ScenarioFileError(
            f"{path}: 'gpusPerNode' must be an integer of at least 1, got {gpus_per_node!r}"
        )
    raw_modules = data["modules"]
    if not isinstance(raw_modules, dict):
        raise ScenarioFileError(f"{path}: 'modules' must be a mapping, got {raw_modules!r}")
    unknown = sorted(str(name) for name in raw_modules if name not in MODULE_NAMES)
    if unknown:
        raise ScenarioFileError(f"{path}: unknown modules {unknown}; known modules: {list(MODULE_NAMES)}")
    missing = [name for name in MODULE_NAMES if name not in raw_modules]
    if missing:
        raise ScenarioFileError(f"{path}: missing modules {missing}")
    non_boolean = {name: value for name, value in raw_modules.items() if not isinstance(value, bool)}
    if non_boolean:
        raise ScenarioFileError(f"{path}: module values must be booleans, got {non_boolean!r}")
    return Scenario(profile=profile, gpusPerNode=gpus_per_node, modules=Modules(**raw_modules))


def parse_module_list(text: str) -> tuple[str, ...]:
    return tuple(text.split(","))


def without(scenario: Scenario, names: tuple[str, ...]) -> Scenario:
    unknown = [name for name in names if name not in MODULE_NAMES]
    if unknown:
        raise UnknownModuleError(
            f"unknown modules in --without: {unknown}; known modules: {list(MODULE_NAMES)}"
        )
    modules = dataclasses.replace(scenario.modules, **{name: False for name in names})
    return dataclasses.replace(scenario, modules=modules)


def validate(scenario: Scenario) -> None:
    modules = scenario.modules
    problems: list[str] = []
    if modules.gpuDra and modules.gpuPlugin:
        problems.append("gpuDra and gpuPlugin cannot both be on; switch one off")
    if modules.health and not modules.gpuDra:
        problems.append("health needs gpuDra; switch health off or keep gpuDra on")
    if modules.nic and not modules.gpuDra:
        problems.append("nic needs gpuDra; switch nic off or keep gpuDra on")
    if modules.computeDomain and not modules.gpuDra:
        problems.append("computeDomain needs gpuDra; switch computeDomain off or keep gpuDra on")
    if modules.mig and not modules.gpuPlugin:
        problems.append("mig needs gpuPlugin; switch mig off or keep gpuPlugin on")
    if problems:
        raise InvalidModulesError(f"invalid module combination {modules}: " + "; ".join(problems))
