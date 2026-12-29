import json
from pathlib import Path

import yaml

from lab.checking import Check, CheckFailedError, run_checks
from lab.checks_monitoring import curl_get, service_url, wait_until_ok
from lab.cluster import MANIFESTS, MONITORING_MODULE_MANIFESTS
from lab.kube import (
    JsonObject,
    Lab,
    as_list,
    as_object,
    as_str,
    field,
    kubectl,
)
from lab.scenario import REPO_ROOT

VMALERT_SERVICE = "vmalert-vm"
VMALERT_PORT = 8080
# A module that is on has this namespace.
MODULE_NAMESPACES = {"gpuDra": "gpu-operator", "health": "nvsentinel"}
REQUIRED_ANNOTATIONS = ("summary", "runbook")
QUIET_STATE = "inactive"
RUNBOOKS = REPO_ROOT / "runbooks"
RUNBOOK_INDEX = "README.md"


class AlertManifestError(CheckFailedError):
    pass


def namespace_exists(lab: Lab, namespace: str) -> bool:
    return bool(kubectl(lab, ["get", "namespace", namespace, "--ignore-not-found", "-o", "name"]).strip())


def alert_manifests(lab: Lab) -> list[Path]:
    on = [module for module, namespace in MODULE_NAMESPACES.items() if namespace_exists(lab, namespace)]
    known = {manifest for manifests in MONITORING_MODULE_MANIFESTS.values() for manifest in manifests}
    unknown = [path.name for path in sorted(MANIFESTS.glob("alerts-*.yaml")) if path not in known]
    if unknown:
        raise AlertManifestError(f"alert files without a module in MONITORING_MODULE_MANIFESTS: {unknown}")
    return [
        manifest
        for module in on
        for manifest in MONITORING_MODULE_MANIFESTS[module]
        if manifest.name.startswith("alerts-")
    ]


def defined_alerts(manifest: Path) -> list[str]:
    names: list[str] = []
    for document in yaml.safe_load_all(manifest.read_text()):
        for group in as_list(field(as_object(document, str(manifest)), "spec", "groups"), "spec.groups"):
            for rule in as_list(as_object(group, "spec.groups[]").get("rules"), "spec.groups[].rules"):
                alert = as_object(rule, "spec.groups[].rules[]").get("alert")
                if alert is not None:
                    names.append(as_str(alert, "spec.groups[].rules[].alert"))
    return names


def alert_runbooks(manifest: Path) -> dict[str, str | None]:
    runbooks: dict[str, str | None] = {}
    for document in yaml.safe_load_all(manifest.read_text()):
        for group in as_list(field(as_object(document, str(manifest)), "spec", "groups"), "spec.groups"):
            for rule in as_list(as_object(group, "spec.groups[]").get("rules"), "spec.groups[].rules"):
                body = as_object(rule, "spec.groups[].rules[]")
                if body.get("alert") is None:
                    continue
                annotations = as_object(body.get("annotations", {}), "spec.groups[].rules[].annotations")
                runbook = annotations.get("runbook")
                runbooks[as_str(body["alert"], "spec.groups[].rules[].alert")] = (
                    as_str(runbook, "annotations.runbook") if runbook else None
                )
    return runbooks


def runbook_problems(manifests: list[Path], repo_root: Path, runbooks: Path) -> list[str]:
    # Reads the files only: every alert needs an existing runbook, every runbook needs an alert.
    problems: list[str] = []
    alerts: set[str] = set()
    for manifest in manifests:
        for name, runbook in alert_runbooks(manifest).items():
            alerts.add(name)
            if runbook is None:
                problems.append(f"{name} in {manifest.name} has no runbook annotation")
            elif not (repo_root / runbook).is_file():
                problems.append(f"{name} in {manifest.name} points to {runbook}, which is not a file")
    for file in sorted(runbooks.glob("*.md")):
        if file.name != RUNBOOK_INDEX and file.stem not in alerts:
            problems.append(f"{file.name} belongs to no alert in manifests/alerts-*.yaml")
    return problems


def expected_alerts(lab: Lab) -> list[str]:
    return [name for manifest in alert_manifests(lab) for name in defined_alerts(manifest)]


def loaded_rules(lab: Lab) -> list[JsonObject]:
    text = curl_get(lab, f"{service_url(lab, VMALERT_SERVICE, VMALERT_PORT)}/api/v1/rules", {})
    document = as_object(json.loads(text), "vmalert rules response")
    groups = as_list(field(document, "data", "groups"), "data.groups")
    rules: list[JsonObject] = []
    for group in groups:
        for rule in as_list(as_object(group, "data.groups[]").get("rules"), "data.groups[].rules"):
            rules.append(as_object(rule, "data.groups[].rules[]"))
    return rules


def our_rules(lab: Lab) -> list[JsonObject]:
    names = expected_alerts(lab)
    rules = loaded_rules(lab)
    missing = [name for name in names if not any(rule.get("name") == name for rule in rules)]
    if missing:
        raise CheckFailedError(f"alerts defined in the repository but not loaded in vmalert: {missing}")
    return [rule for rule in rules if rule.get("name") in names]


def rule_problem(rule: JsonObject) -> str:
    last_error = rule.get("lastError")
    if rule.get("health") != "ok" or last_error:
        return f"{rule.get('name')}: health {rule.get('health')!r}, lastError {last_error!r}"
    return ""


def loaded_without_error(lab: Lab) -> None:
    problems = [problem for problem in (rule_problem(rule) for rule in our_rules(lab)) if problem]
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_loaded(lab: Lab) -> None:
    wait_until_ok(loaded_without_error, lab)


def check_metadata(lab: Lab) -> None:
    problems: list[str] = []
    for rule in our_rules(lab):
        labels = as_object(rule.get("labels", {}), "rule.labels")
        annotations = as_object(rule.get("annotations", {}), "rule.annotations")
        missing = [name for name in REQUIRED_ANNOTATIONS if not annotations.get(name)]
        if not labels.get("severity"):
            missing.append("label severity")
        if missing:
            problems.append(f"{rule.get('name')} lacks {missing}")
    problems.extend(runbook_problems(sorted(MANIFESTS.glob("alerts-*.yaml")), REPO_ROOT, RUNBOOKS))
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_quiet(lab: Lab) -> None:
    active: list[str] = []
    for rule in our_rules(lab):
        if rule.get("state") != QUIET_STATE:
            alerts = as_list(rule.get("alerts", []), "rule.alerts")
            labels = [as_object(alert, "rule.alerts[]").get("labels") for alert in alerts]
            active.append(f"{rule.get('name')} is {rule.get('state')}: {labels}")
    if active:
        raise CheckFailedError("; ".join(active))


def check_becomes_quiet(lab: Lab) -> None:
    # Metrics lag behind a build, so an alert can be pending for a moment. A real fault stays active.
    wait_until_ok(check_quiet, lab)


def check_alerts(lab: Lab) -> bool:
    checks: list[Check] = [
        (
            "every alert in manifests/alerts-*.yaml that applies is loaded in vmalert without error",
            check_loaded,
        ),
        (
            "every alert has a severity, a summary and an existing runbook; every runbook has an alert",
            check_metadata,
        ),
        ("no alert is pending or firing", check_becomes_quiet),
    ]
    return run_checks(lab, checks)
