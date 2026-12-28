import subprocess
from collections.abc import Mapping

from lab.scenario import REPO_ROOT, LabError


class CommandError(LabError):
    pass


def run_command(command: list[str], env: Mapping[str, str]) -> str:
    # cwd is the repo root because the cluster configs and helmfile use repo-relative paths.
    result = subprocess.run(command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise CommandError(f"{' '.join(command)} exited with {result.returncode}:\n{output}")
    return result.stdout
