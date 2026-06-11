from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from latune.metrics import BenchmarkResult


@dataclass
class StepResult:
    reward: float
    state: BenchmarkResult
    action: dict[str, Any]


class TuningEnv(ABC):
    @abstractmethod
    def env_init(self) -> BenchmarkResult:
        raise NotImplementedError

    @abstractmethod
    def step(self, action: list[float]) -> StepResult:
        raise NotImplementedError

    def env_close(self) -> None:
        return None

