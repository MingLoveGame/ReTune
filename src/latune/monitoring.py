from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from latune.executors import Executor, LocalExecutor


@dataclass
class MetricSnapshot:
    source: str
    metrics: dict[str, Any]


class CephMonitor:
    """Collect Ceph status through safe read-only commands."""

    def __init__(self, executor: Executor | None = None) -> None:
        self.executor = executor or LocalExecutor(check=False)

    def collect(self) -> MetricSnapshot:
        return MetricSnapshot(
            source="ceph",
            metrics={
                "status": self._json_command("ceph status -f json"),
                "health": self._json_command("ceph health detail -f json"),
                "osd_perf": self._json_command("ceph osd perf -f json"),
            },
        )

    def _json_command(self, command: str) -> dict[str, Any]:
        output = self.executor.run(command)
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return {"raw": output}


class HostMonitor:
    """Collect host-side Linux metrics without external dependencies."""

    def collect(self) -> MetricSnapshot:
        return MetricSnapshot(
            source="host",
            metrics={
                "cpu": self._read_first_line(Path("/proc/stat")),
                "memory": self._read_key_values(Path("/proc/meminfo")),
                "disk": self._read_lines(Path("/proc/diskstats")),
                "network": self._read_lines(Path("/proc/net/dev")),
            },
        )

    def _read_first_line(self, path: Path) -> str | None:
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[0]

    def _read_lines(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8", errors="replace").splitlines()

    def _read_key_values(self, path: Path) -> dict[str, int]:
        values: dict[str, int] = {}
        if not path.exists():
            return values
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if ":" not in line:
                continue
            key, raw_value = line.split(":", 1)
            parts = raw_value.strip().split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0])
        return values


class PrometheusClient:
    """Small Prometheus instant-query client for the monitoring pipeline."""

    def __init__(self, base_url: str = "http://127.0.0.1:9090", timeout: int = 10) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def query(self, expression: str) -> dict[str, Any]:
        params = urllib.parse.urlencode({"query": expression})
        url = f"{self.base_url}/api/v1/query?{params}"
        with urllib.request.urlopen(url, timeout=self.timeout) as response:
            payload = response.read().decode("utf-8")
        return json.loads(payload)

