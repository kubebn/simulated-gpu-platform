from lab.checks_mokka import MOKKA_CONTAINER, MOKKA_NAMESPACE, mokka_pods
from lab.kube import Lab, item_name, kubectl, pod_node
from lab.scenario import LabError

CTL = "nvml-mock-ctl"


class CtlCommandError(LabError):
    pass


class NoMokkaPodError(LabError):
    pass


def ctl_arguments(command: str, gpu: int) -> list[str]:
    # "temp 142" for GPU 3 becomes: nvml-mock-ctl temp --gpu 3 142
    words = command.split()
    if not words:
        raise CtlCommandError("an empty ctl command cannot be run")
    return [CTL, words[0], "--gpu", str(gpu), *words[1:]]


def mokka_pod_name(lab: Lab, node: str) -> str:
    pods = [pod for pod in mokka_pods(lab) if pod_node(pod) == node]
    if len(pods) != 1:
        raise NoMokkaPodError(f"expected one Mokka pod on node {node}, found {[item_name(p) for p in pods]}")
    return item_name(pods[0])


def run_ctl(lab: Lab, node: str, gpu: int, command: str) -> str:
    arguments = ["exec", "-n", MOKKA_NAMESPACE, mokka_pod_name(lab, node), "-c", MOKKA_CONTAINER, "--"]
    return kubectl(lab, [*arguments, *ctl_arguments(command, gpu)])
