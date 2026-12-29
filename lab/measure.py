"""Memory and disk measurements for one ci run."""

import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from lab.command import run_command
from lab.kube import as_list, as_object, as_str
from lab.scenario import LabError

# Docker prints binary units (KiB) in `stats` and decimal units (kB) in `system df`.
UNITS: dict[str, int] = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "kB": 1000,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
}
SIZE = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*")
STATS_COMMAND = ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"]
DF_COMMAND = ["docker", "system", "df", "--format", "json"]
DF_VERBOSE_COMMAND = ["docker", "system", "df", "--verbose", "--format", "json"]
CACHE_VOLUME = "lab-cache"
STOP_TIMEOUT_SECONDS = 60.0


class SizeParseError(LabError):
    pass


class DockerOutputError(LabError):
    pass


class SamplerStuckError(LabError):
    pass


class SamplerDiedError(LabError):
    pass


@dataclass(frozen=True)
class MemoryReport:
    peak_bytes: int | None
    peak_at: datetime | None
    samples: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class DiskSnapshot:
    docker_bytes: dict[str, int]
    cache_volume_bytes: int | None


def parse_size(text: str) -> int:
    match = SIZE.fullmatch(text)
    if match is None:
        raise SizeParseError(f"cannot read a size from {text!r}")
    unit = match.group(2)
    if unit not in UNITS:
        raise SizeParseError(f"unknown unit {unit!r} in {text!r}; known units: {sorted(UNITS)}")
    return round(float(match.group(1)) * UNITS[unit])


def parse_stats(output: str, prefix: str) -> int | None:
    """Total memory of the containers whose name starts with prefix, or None when there are none."""
    total = 0
    found = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        name, separator, usage = line.partition("\t")
        if not separator:
            raise DockerOutputError(f"docker stats line has no tab between name and usage: {line!r}")
        if name.startswith(prefix):
            total += parse_size(usage.split(" / ")[0])
            found += 1
    return total if found else None


def take_sample(prefix: str) -> int | None:
    return parse_stats(run_command(STATS_COMMAND, os.environ), prefix)


class MemorySampler:
    """Takes the memory of all containers with a name prefix in a background thread."""

    def __init__(self, prefix: str, interval_seconds: float) -> None:
        self.prefix = prefix
        self.interval_seconds = interval_seconds
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name="memory-sampler", daemon=True)
        self.peak_bytes: int | None = None
        self.peak_at: datetime | None = None
        self.samples = 0
        self.errors: list[str] = []
        self.finished = False

    def start(self) -> None:
        self.thread.start()

    def run(self) -> None:
        while not self.stopping.is_set():
            self.sample_once()
            self.stopping.wait(self.interval_seconds)
        self.finished = True

    def sample_once(self) -> None:
        now = datetime.now(UTC)
        try:
            total = take_sample(self.prefix)
        except (LabError, FileNotFoundError) as error:
            self.errors.append(f"{now.isoformat(timespec='seconds')}: {error}")
            return
        if total is None:
            return
        self.samples += 1
        if self.peak_bytes is None or total > self.peak_bytes:
            self.peak_bytes = total
            self.peak_at = now

    def stop(self) -> MemoryReport:
        self.stopping.set()
        self.thread.join(timeout=STOP_TIMEOUT_SECONDS)
        if self.thread.is_alive():
            raise SamplerStuckError(f"the memory sampler did not stop within {STOP_TIMEOUT_SECONDS}s")
        if not self.finished:
            raise SamplerDiedError("the memory sampler thread died; its traceback is in the output above")
        return MemoryReport(
            peak_bytes=self.peak_bytes,
            peak_at=self.peak_at,
            samples=self.samples,
            errors=tuple(self.errors),
        )


def json_lines(output: str, command: list[str]) -> list[object]:
    try:
        return [json.loads(line) for line in output.splitlines() if line.strip()]
    except json.JSONDecodeError as error:
        raise DockerOutputError(f"{' '.join(command)} printed invalid JSON: {error}\n{output}") from error


def docker_totals() -> dict[str, int]:
    totals: dict[str, int] = {}
    for line in json_lines(run_command(DF_COMMAND, os.environ), DF_COMMAND):
        entry = as_object(line, "docker system df line")
        totals[as_str(entry.get("Type"), "Type")] = parse_size(as_str(entry.get("Size"), "Size"))
    return totals


def cache_volume_size() -> int | None:
    documents = json_lines(run_command(DF_VERBOSE_COMMAND, os.environ), DF_VERBOSE_COMMAND)
    if len(documents) != 1:
        raise DockerOutputError(
            f"{' '.join(DF_VERBOSE_COMMAND)} printed {len(documents)} documents, expected 1"
        )
    document = as_object(documents[0], "docker system df -v")
    for volume in as_list(document.get("Volumes"), "Volumes"):
        entry = as_object(volume, "Volumes[]")
        if entry.get("Name") == CACHE_VOLUME:
            return parse_size(as_str(entry.get("Size"), "Volumes[].Size"))
    return None


def read_disk() -> DiskSnapshot:
    return DiskSnapshot(docker_bytes=docker_totals(), cache_volume_bytes=cache_volume_size())


def disk_growth(before: DiskSnapshot, after: DiskSnapshot) -> dict[str, int]:
    types = sorted(set(before.docker_bytes) | set(after.docker_bytes))
    growth = {name: after.docker_bytes.get(name, 0) - before.docker_bytes.get(name, 0) for name in types}
    return {**growth, "total": sum(growth.values())}
