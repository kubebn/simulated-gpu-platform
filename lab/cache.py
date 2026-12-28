"""One container that downloads each image once and serves it to every kind node."""

import os

from lab.command import run_command
from lab.scenario import REPO_ROOT

NAME = "lab-cache"
IMAGE = (
    "ghcr.io/project-zot/zot:v2.1.24@sha256:d8e106547699efc16c0267d7ff29efd7b17d93ecfc8c3b4d76437c2a690d9030"
)
CONFIG = REPO_ROOT / "clusters" / "cache" / "zot.json"


def docker(args: list[str]) -> str:
    return run_command(["docker", *args], os.environ)


def names(args: list[str]) -> list[str]:
    return docker([*args, "--filter", f"name=^{NAME}$"]).split()


def ensure_running() -> None:
    """Call this after a kind cluster exists, because kind creates the Docker network."""
    if names(["ps", "--format", "{{.Names}}"]):
        return
    if names(["ps", "--all", "--format", "{{.Names}}"]):
        docker(["start", NAME])
        return
    mounts = ["--volume", f"{NAME}:/var/lib/registry", "--volume", f"{CONFIG}:/etc/zot/config.json:ro"]
    docker(["run", "--detach", "--name", NAME, "--network", "kind", *mounts, IMAGE])


def remove() -> None:
    if names(["ps", "--all", "--format", "{{.Names}}"]):
        docker(["rm", "--force", NAME])
    if names(["volume", "ls", "--format", "{{.Name}}"]):
        docker(["volume", "rm", NAME])
