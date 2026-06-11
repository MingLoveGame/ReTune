from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass
class BenchmarkResult:
    iops: float | None = None
    latency: float | None = None
    bandwidth: float | None = None
    raw: str = ""


def _first_number(text: str) -> float | None:
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    return float(match.group(0)) if match else None


def parse_rados_bench(output: str) -> BenchmarkResult:
    result = BenchmarkResult(raw=output)
    for line in output.splitlines():
        lower = line.lower()
        if "average iops" in lower or lower.strip().startswith("iops"):
            result.iops = _first_number(line)
        elif "average latency" in lower or "avg latency" in lower:
            result.latency = _first_number(line)
        elif "bandwidth" in lower or "bw" in lower:
            number = _first_number(line)
            if number is not None:
                result.bandwidth = number
    return result


def parse_ses_html(html_content: str) -> dict[str, Any]:
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise RuntimeError("Install beautifulsoup4 to parse SES reports") from exc

    soup = BeautifulSoup(html_content, "html.parser")
    result: dict[str, Any] = {"summary": {}, "performance_tests": {}}
    summary_table = soup.find("table", {"id": "summary-table"})
    if summary_table:
        for row in summary_table.find_all("tr", id=re.compile(r"^indicator_")):
            cells = row.find_all("td")
            if len(cells) < 5:
                continue
            test_name = cells[0].get_text(strip=True)
            metrics: dict[str, float | int] = {}
            for metric in cells[3:]:
                text = metric.get_text(strip=True)
                if ":" not in text:
                    continue
                key, value = text.split(":", 1)
                number = _first_number(value)
                if number is None:
                    continue
                clean_key = key.strip().replace("(", "_").replace(")", "").replace(" ", "_")
                metrics[clean_key] = number
            if "OPS" in test_name:
                result["summary"]["OPS"] = metrics
            elif "带宽" in test_name or "Throughput" in test_name:
                result["summary"]["Throughput"] = metrics
    return result


def score_result(default: BenchmarkResult, current: BenchmarkResult, objective: str) -> float:
    objective = objective.lower()
    if objective in {"iops", "throughput"}:
        return _ratio_gain(default.iops, current.iops, higher_is_better=True)
    if objective in {"latency", "tail_latency"}:
        return _ratio_gain(default.latency, current.latency, higher_is_better=False)
    if objective in {"bw", "bandwidth"}:
        return _ratio_gain(default.bandwidth, current.bandwidth, higher_is_better=True)
    raise ValueError(f"Unsupported objective: {objective}")


def _ratio_gain(default: float | None, current: float | None, higher_is_better: bool) -> float:
    if default in (None, 0) or current is None:
        raise ValueError("Cannot score missing or zero benchmark values")
    if higher_is_better:
        return (current - default) / default
    return (default - current) / default

