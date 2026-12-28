import base64
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from lab.checking import Check, CheckFailedError, run_checks
from lab.checks_alerts import MODULE_NAMESPACES, namespace_exists
from lab.checks_monitoring import CURL_SECONDS, MONITORING_NAMESPACE, metric_query, service_url, wait_until_ok
from lab.cluster import DASHBOARD_MODULES, DASHBOARDS
from lab.command import CommandError
from lab.kube import JsonObject, Lab, UnexpectedJsonError, as_list, as_object, as_str, field, kubectl_json
from lab.scenario import LabError

GRAFANA_SERVICE = "vm-grafana"
GRAFANA_PORT = 80
GRAFANA_SECRET = "vm-grafana"
# A panel marked with one of these sentences in its description may be empty on a healthy cluster.
EMPTY_WHEN_HEALTHY = "Empty when nothing is wrong."
EMPTY_WITHOUT_HEALTH = "Empty unless the health module is on."
HEALTH_MODULE = "health"
# A panel type that shows no query result needs no unit.
PANEL_TYPES_WITHOUT_DATA = ("text",)


class DashboardFileError(CheckFailedError):
    pass


class GrafanaRequestError(LabError):
    pass


@dataclass(frozen=True)
class QueryOutcome:
    panel: JsonObject
    expression: str
    series: int
    error: str


def read_dashboard(path: Path) -> JsonObject:
    return as_object(json.loads(path.read_text()), str(path))


def applicable_dashboards(lab: Lab) -> list[Path]:
    unknown = [path.name for path in sorted(DASHBOARDS.glob("*.json")) if path not in DASHBOARD_MODULES]
    if unknown:
        raise DashboardFileError(f"dashboard files without a module in DASHBOARD_MODULES: {unknown}")
    return [
        path
        for path, module in DASHBOARD_MODULES.items()
        if module is None or namespace_exists(lab, MODULE_NAMESPACES[module])
    ]


def panels(dashboard: JsonObject) -> list[JsonObject]:
    return [as_object(panel, "panels[]") for panel in as_list(dashboard.get("panels"), "panels")]


def panel_title(panel: JsonObject) -> str:
    return str(panel.get("title"))


def grafana_credentials(lab: Lab) -> str:
    secret = field(kubectl_json(lab, ["get", "secret", GRAFANA_SECRET, "-n", MONITORING_NAMESPACE]), "data")
    data = as_object(secret, "secret data")
    user = base64.b64decode(as_str(data.get("admin-user"), "data.admin-user")).decode()
    password = base64.b64decode(as_str(data.get("admin-password"), "data.admin-password")).decode()
    return f"{user}:{password}"


def grafana_get(lab: Lab, path: str) -> str:
    # The credentials go to curl on stdin, so they appear in no command line and no error message.
    url = f"{service_url(lab, GRAFANA_SERVICE, GRAFANA_PORT)}{path}"
    command = ["docker", "exec", "-i", lab.control_plane, "curl", "-sS", "--max-time", str(CURL_SECONDS)]
    command += ["--fail-with-body", "--config", "-", url]
    result = subprocess.run(
        command, input=f'user = "{grafana_credentials(lab)}"\n', capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise GrafanaRequestError(
            f"GET {url} exited with {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result.stdout


def dashboard_in_grafana(lab: Lab, path: Path) -> None:
    expected = read_dashboard(path)
    uid = as_str(expected.get("uid"), f"{path.name} uid")
    try:
        text = grafana_get(lab, f"/api/dashboards/uid/{uid}")
    except GrafanaRequestError as error:
        raise CheckFailedError(f"{path.name}: uid {uid} is not in Grafana: {error}") from error
    loaded = as_object(field(as_object(json.loads(text), "grafana response"), "dashboard"), "dashboard")
    if loaded.get("title") != expected.get("title"):
        raise CheckFailedError(
            f"{path.name}: Grafana has title {loaded.get('title')!r} for uid {uid}, "
            f"expected {expected.get('title')!r}"
        )


def dashboards_loaded(lab: Lab) -> None:
    for path in applicable_dashboards(lab):
        dashboard_in_grafana(lab, path)


def check_loaded(lab: Lab) -> None:
    wait_until_ok(dashboards_loaded, lab)


def match_everything(dashboard: JsonObject, expression: str) -> str:
    templating = as_object(dashboard.get("templating"), "templating")
    for variable in as_list(templating.get("list"), "templating.list"):
        entry = as_object(variable, "templating.list[]")
        name = as_str(entry.get("name"), "templating.list[].name")
        everything = as_str(entry.get("allValue"), f"variable {name} allValue")
        expression = expression.replace(f"${name}", everything)
    return expression


def query_outcome(lab: Lab, dashboard: JsonObject, panel: JsonObject, target: object) -> QueryOutcome:
    expression = as_str(as_object(target, "targets[]").get("expr"), "targets[].expr")
    try:
        series = len(metric_query(lab, match_everything(dashboard, expression)))
    except (CommandError, UnexpectedJsonError) as error:
        return QueryOutcome(panel, expression, 0, str(error))
    return QueryOutcome(panel, expression, series, "")


def query_outcomes(lab: Lab) -> list[QueryOutcome]:
    outcomes: list[QueryOutcome] = []
    for path in applicable_dashboards(lab):
        dashboard = read_dashboard(path)
        for panel in panels(dashboard):
            for target in as_list(panel.get("targets", []), "panel targets"):
                outcomes.append(query_outcome(lab, dashboard, panel, target))
    return outcomes


def check_queries_run(lab: Lab) -> None:
    failed = [f"{panel_title(o.panel)}: {o.expression}: {o.error}" for o in query_outcomes(lab) if o.error]
    if failed:
        raise CheckFailedError("queries that fail:\n" + "\n".join(failed))


def may_be_empty(lab: Lab, panel: JsonObject) -> bool:
    description = str(panel.get("description", ""))
    if EMPTY_WHEN_HEALTHY in description:
        return True
    return EMPTY_WITHOUT_HEALTH in description and not namespace_exists(lab, MODULE_NAMESPACES[HEALTH_MODULE])


def queries_return_data(lab: Lab) -> None:
    empty = [
        f"{panel_title(o.panel)}: {o.expression}"
        for o in query_outcomes(lab)
        if not o.error and o.series == 0 and not may_be_empty(lab, o.panel)
    ]
    if empty:
        raise CheckFailedError("queries that return no data:\n" + "\n".join(empty))


def check_queries_return_data(lab: Lab) -> None:
    wait_until_ok(queries_return_data, lab)


def check_panel_metadata(lab: Lab) -> None:
    problems: list[str] = []
    for path in applicable_dashboards(lab):
        for panel in panels(read_dashboard(path)):
            missing = [name for name in ("title", "description") if not panel.get(name)]
            unit = field(panel, "fieldConfig", "defaults", "unit") if "fieldConfig" in panel else None
            if panel.get("type") not in PANEL_TYPES_WITHOUT_DATA and not unit:
                missing.append("unit")
            if missing:
                problems.append(f"{path.name} panel {panel_title(panel)!r} lacks {missing}")
    if problems:
        raise CheckFailedError("; ".join(problems))


def check_dashboards(lab: Lab) -> bool:
    checks: list[Check] = [
        ("every dashboards/*.json that applies is in Grafana with the same uid and title", check_loaded),
        ("every panel query runs in VictoriaMetrics without an error", check_queries_run),
        (
            "every panel query returns data unless its description says it may be empty",
            check_queries_return_data,
        ),
        ("every panel has a title, a description and a unit", check_panel_metadata),
    ]
    return run_checks(lab, checks)
