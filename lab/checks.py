from collections.abc import Callable

from lab.checks_alerts import check_alerts
from lab.checks_core import check_core
from lab.checks_dashboards import check_dashboards
from lab.checks_gpu import check_gpu
from lab.checks_health import check_health, check_restart_is_no_fault
from lab.checks_mokka import check_mokka
from lab.checks_monitoring import check_monitoring
from lab.checks_netpol import check_netpol
from lab.checks_quiet import check_quiet_baseline
from lab.checks_rack import check_rack
from lab.checks_sharing import check_sharing
from lab.kube import Lab, find_lab
from lab.scenario import LabError


class UnknownCheckError(LabError):
    pass


CHECKS: dict[str, Callable[[Lab], bool]] = {
    "core": check_core,
    "mokka": check_mokka,
    "gpu": check_gpu,
    "monitoring": check_monitoring,
    "alerts": check_alerts,
    "dashboards": check_dashboards,
    "health": check_health,
    "netpol": check_netpol,
    "dcgm-restart": check_restart_is_no_fault,
    "quiet": check_quiet_baseline,
    "rack": check_rack,
    "sharing": check_sharing,
}


def run(name: str) -> bool:
    if name not in CHECKS:
        raise UnknownCheckError(f"unknown check {name!r}; known checks: {sorted(CHECKS)}")
    return CHECKS[name](find_lab())
