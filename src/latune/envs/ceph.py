from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from latune.actions import ParameterSpace
from latune.envs.base import StepResult, TuningEnv
from latune.executors import DryRunExecutor, Executor, LocalExecutor
from latune.metrics import BenchmarkResult, parse_rados_bench, parse_ses_html, score_result


@dataclass
class CephBenchmark:
    workload: str = "write"
    pool: str = "testpool"
    seconds: int = 120
    block_size: str = "16K"
    threads: int = 4096
    ses_command: str | None = None
    ses_report_path: str | None = None


class CephEnv(TuningEnv):
    def __init__(
        self,
        knob_path: str | Path,
        benchmark: CephBenchmark | None = None,
        objective: str = "bandwidth",
        osd_ids: list[int] | None = None,
        executor: Executor | None = None,
        dry_run: bool = False,
        restart_wait_seconds: int = 30,
    ) -> None:
        self.parameter_space = ParameterSpace.from_file(knob_path)
        self.benchmark = benchmark or CephBenchmark()
        self.objective = objective
        self.osd_ids = osd_ids or []
        self.executor = executor or (DryRunExecutor() if dry_run else LocalExecutor())
        self.restart_wait_seconds = restart_wait_seconds
        self.default_result: BenchmarkResult | None = None
        self.current_result = BenchmarkResult()
        self.step_num = 0

    @property
    def important_knobs(self) -> list[str]:
        return self.parameter_space.names

    def env_init(self) -> BenchmarkResult:
        self.apply_config(self.parameter_space.defaults())
        self.default_result = self.run_benchmark()
        self.current_result = self.default_result
        return self.default_result

    def env_close(self) -> None:
        if self.benchmark.workload in {"seq", "rand"}:
            self.executor.run(f"rados -p {self.benchmark.pool} cleanup")

    def step(self, action: list[float]) -> StepResult:
        if self.default_result is None:
            raise RuntimeError("Call env_init() before step().")
        self.step_num += 1
        config = self.parameter_space.vector_to_config(action)
        self.apply_config(config)
        self.current_result = self.run_benchmark()
        reward = score_result(self.default_result, self.current_result, self.objective)
        return StepResult(reward=reward, state=self.current_result, action=config)

    def apply_config(self, config: dict[str, Any]) -> None:
        for knob, value in config.items():
            self.executor.run(f"ceph config set osd {knob} {value}")
        self.restart_osds()

    def restart_osds(self) -> None:
        for osd_id in self.osd_ids:
            self.executor.run(f"ceph orch daemon restart osd.{osd_id}")
        if self.osd_ids:
            time.sleep(self.restart_wait_seconds)

    def run_benchmark(self) -> BenchmarkResult:
        workload = self.benchmark.workload
        if workload == "write":
            command = (
                f"rados bench -p {self.benchmark.pool} {self.benchmark.seconds} "
                f"write -b {self.benchmark.block_size} -t {self.benchmark.threads}"
            )
            return parse_rados_bench(self.executor.run(command))
        if workload in {"seq", "rand"}:
            command = f"rados bench -p {self.benchmark.pool} {self.benchmark.seconds} {workload}"
            return parse_rados_bench(self.executor.run(command))
        if workload.startswith("PERF_"):
            return self.run_ses_benchmark()
        raise ValueError(f"Unsupported Ceph workload: {workload}")

    def run_ses_benchmark(self) -> BenchmarkResult:
        if not self.benchmark.ses_command or not self.benchmark.ses_report_path:
            raise ValueError("SES workloads require ses_command and ses_report_path")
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

    def get_action(self, action: list[float]) -> dict[str, Any]:
        return self.parameter_space.vector_to_config(action)

