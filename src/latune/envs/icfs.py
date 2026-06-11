from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from latune.actions import ParameterSpace
from latune.envs.base import StepResult, TuningEnv
from latune.executors import DryRunExecutor, Executor, LocalExecutor
from latune.metrics import BenchmarkResult, parse_ses_html, score_result


@dataclass
class ICFSBenchmark:
    workload: str = "PERF_002"
    ses_command: str | None = None
    ses_report_path: str | None = None


class ICFSEnv(TuningEnv):
    def __init__(
        self,
        knob_path: str | Path,
        benchmark: ICFSBenchmark | None = None,
        objective: str = "bandwidth",
        executor: Executor | None = None,
        config_target: str = "oss",
        dry_run: bool = False,
        restart_commands: list[str] | None = None,
        restart_wait_seconds: int = 20,
    ) -> None:
        self.parameter_space = ParameterSpace.from_file(knob_path)
        self.benchmark = benchmark or ICFSBenchmark()
        self.objective = objective
        self.executor = executor or (DryRunExecutor() if dry_run else LocalExecutor())
        self.config_target = config_target
        self.restart_commands = restart_commands or []
        self.restart_wait_seconds = restart_wait_seconds
        self.default_result: BenchmarkResult | None = None
        self.current_result = BenchmarkResult()

    @property
    def important_knobs(self) -> list[str]:
        return self.parameter_space.names

    def env_init(self) -> BenchmarkResult:
        self.apply_config(self.parameter_space.defaults())
        self.default_result = self.run_benchmark()
        self.current_result = self.default_result
        return self.default_result

    def step(self, action: list[float]) -> StepResult:
        if self.default_result is None:
            raise RuntimeError("Call env_init() before step().")
        config = self.parameter_space.vector_to_config(action)
        self.apply_config(config)
        self.current_result = self.run_benchmark()
        reward = score_result(self.default_result, self.current_result, self.objective)
        return StepResult(reward=reward, state=self.current_result, action=config)

    def apply_config(self, config: dict[str, Any]) -> None:
        for knob, value in config.items():
            self.executor.run(f"icfs config set {self.config_target} {knob} {value}")
            if knob == "client_oc_size":
                self.executor.run(f"icfs config set {self.config_target} client_oc_max_dirty {value}")
                self.executor.run(f"icfs config set {self.config_target} client_oc_max_objects {int(value / 100000)}")
        self.restart_services()

    def restart_services(self) -> None:
        for command in self.restart_commands:
            self.executor.run(command)
        if self.restart_commands:
            time.sleep(self.restart_wait_seconds)

    def run_benchmark(self) -> BenchmarkResult:
        if not self.benchmark.ses_command or not self.benchmark.ses_report_path:
            raise ValueError("ICFS benchmarks require ses_command and ses_report_path")
        self.executor.run(self.benchmark.ses_command)
        html = Path(self.benchmark.ses_report_path).read_text(encoding="utf-8")
        data = parse_ses_html(html)
        throughput = data.get("summary", {}).get("Throughput", {})
        bandwidth = (
            throughput.get("总带宽_GB/s）")
            or throughput.get("total_bandwidth_GB/s")
            or next(iter(throughput.values()), None)
        )
        return BenchmarkResult(bandwidth=float(bandwidth) if bandwidth is not None else None, raw=html)

