from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from latune.selection import Sample, SampleBank, Workload


@dataclass
class TuningRequest:
    workload: Workload
    goal: str = "throughput"
    objective: str = "iops"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class OperationResult:
    matched: bool
    similarity: float
    configuration: dict[str, Any] | None = None
    queued_for_maintenance: bool = False
    sample: Sample | None = None


@dataclass
class MaintenanceTask:
    request: TuningRequest
    coverage_gap: float


class MaintenanceQueue:
    """Queue of uncovered workloads for the maintenance phase."""

    def __init__(self, requests: Iterable[TuningRequest] | None = None) -> None:
        self._requests = list(requests or [])

    def add(self, request: TuningRequest) -> None:
        self._requests.append(request)

    def __len__(self) -> int:
        return len(self._requests)

    def pending(self) -> list[TuningRequest]:
        return list(self._requests)

    def pop_least_covered(self, sample_bank: SampleBank) -> MaintenanceTask | None:
        if not self._requests:
            return None

        best_index = 0
        best_gap = -1.0
        for index, request in enumerate(self._requests):
            gap = sample_bank.coverage_gap(request.workload, goal=request.goal)
            if gap > best_gap:
                best_index = index
                best_gap = gap

        request = self._requests.pop(best_index)
        return MaintenanceTask(request=request, coverage_gap=best_gap)


class LaTuneWorkflow:
    """Minimal implementation of the paper's preparation/operation/maintenance loop.

    The workflow intentionally delegates destructive deployment and expensive
    benchmarking to injected callables so the open-source artifact remains safe
    to run without a production file-system cluster.
    """

    def __init__(
        self,
        sample_bank: SampleBank,
        maintenance_queue: MaintenanceQueue | None = None,
        deployer: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.sample_bank = sample_bank
        self.maintenance_queue = maintenance_queue or MaintenanceQueue()
        self.deployer = deployer

    def preparation_phase(self, samples: Iterable[Sample]) -> None:
        for sample in samples:
            self.sample_bank.add(
                workload=sample.workload,
                configuration=sample.configuration,
                goal=sample.goal,
                score=sample.score,
                performance=sample.performance,
                theta=sample.theta,
                metadata=sample.metadata,
            )

    def operation_phase(self, request: TuningRequest, deploy: bool = False) -> OperationResult:
        sample, similarity = self.sample_bank.recommend(request.workload, goal=request.goal)
        if sample is None:
            self.maintenance_queue.add(request)
            return OperationResult(
                matched=False,
                similarity=similarity,
                queued_for_maintenance=True,
            )

        if deploy:
            if self.deployer is None:
                raise RuntimeError("A deployer callable is required when deploy=True")
            self.deployer(sample.configuration)

        return OperationResult(
            matched=True,
            similarity=similarity,
            configuration=sample.configuration,
            queued_for_maintenance=False,
            sample=sample,
        )

    def next_maintenance_task(self) -> MaintenanceTask | None:
        return self.maintenance_queue.pop_least_covered(self.sample_bank)

    def warm_start_theta(self, request: TuningRequest) -> dict[str, list[float]] | None:
        sample, _similarity = self.sample_bank.nearest_sample(request.workload, goal=request.goal)
        return sample.theta if sample else None

    def add_validated_sample(
        self,
        request: TuningRequest,
        configuration: dict[str, Any],
        score: float | None = None,
        performance: dict[str, float] | None = None,
        theta: dict[str, list[float]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        merged_metadata = dict(request.metadata)
        if metadata:
            merged_metadata.update(metadata)
        self.sample_bank.add(
            workload=request.workload,
            configuration=configuration,
            goal=request.goal,
            score=score,
            performance=performance,
            theta=theta,
            metadata=merged_metadata,
        )

