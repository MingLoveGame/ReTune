from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence


DEFAULT_FEATURE_SCALES = (1024.0, 1.0, 1.0, 64.0)
DEFAULT_FEATURE_WEIGHTS = (1.0, 1.0, 1.0, 1.0)


@dataclass
class Workload:
    io_size_kb: float
    read_ratio: float
    randomness: float
    concurrency: float

    def vector(self) -> list[float]:
        return [self.io_size_kb, self.read_ratio, self.randomness, self.concurrency]


@dataclass
class Sample:
    workload: Workload
    configuration: dict[str, Any]
    goal: str = "throughput"
    score: float | None = None
    performance: dict[str, float] | None = None
    theta: dict[str, list[float]] | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class Recommendation:
    sample: Sample | None
    similarity: float
    covered: bool


class SampleBank:
    def __init__(
        self,
        samples: Iterable[Sample] | None = None,
        threshold: float = 0.85,
        feature_scales: Sequence[float] = DEFAULT_FEATURE_SCALES,
        feature_weights: Sequence[float] = DEFAULT_FEATURE_WEIGHTS,
    ):
        self.samples = list(samples or [])
        self.threshold = threshold
        self.feature_scales = tuple(float(x) for x in feature_scales)
        self.feature_weights = tuple(float(x) for x in feature_weights)

    @classmethod
    def from_file(cls, path: str | Path, threshold: float = 0.85) -> "SampleBank":
        with Path(path).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        raw_samples = payload.get("samples", payload) if isinstance(payload, dict) else payload
        samples = [
            Sample(
                workload=Workload(**item["workload"]),
                configuration=item["configuration"],
                goal=item.get("goal", item.get("objective", "throughput")),
                score=item.get("score"),
                performance=item.get("performance"),
                theta=item.get("theta"),
                metadata=item.get("metadata"),
            )
            for item in raw_samples
        ]
        if not isinstance(payload, dict):
            return cls(samples=samples, threshold=threshold)
        return cls(
            samples=samples,
            threshold=payload.get("threshold", threshold),
            feature_scales=payload.get("feature_scales", DEFAULT_FEATURE_SCALES),
            feature_weights=payload.get("feature_weights", DEFAULT_FEATURE_WEIGHTS),
        )

    def to_file(self, path: str | Path) -> None:
        payload = {
            "threshold": self.threshold,
            "feature_scales": list(self.feature_scales),
            "feature_weights": list(self.feature_weights),
            "samples": [
                {
                    "workload": asdict(sample.workload),
                    "configuration": sample.configuration,
                    "goal": sample.goal,
                    "score": sample.score,
                    "performance": sample.performance,
                    "theta": sample.theta,
                    "metadata": sample.metadata,
                }
                for sample in self.samples
            ],
        }
        with Path(path).open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)

    def add(
        self,
        workload: Workload,
        configuration: dict[str, Any],
        score: float | None = None,
        metadata: dict[str, Any] | None = None,
        goal: str = "throughput",
        performance: dict[str, float] | None = None,
        theta: dict[str, list[float]] | None = None,
    ) -> None:
        self.samples.append(
            Sample(
                workload=workload,
                configuration=configuration,
                goal=goal,
                score=score,
                performance=performance,
                theta=theta,
                metadata=metadata,
            )
        )

    def recommend(self, workload: Workload, goal: str | None = None) -> tuple[Sample | None, float]:
        recommendation = self.recommendation(workload, goal=goal)
        return recommendation.sample, recommendation.similarity

    def recommendation(self, workload: Workload, goal: str | None = None) -> Recommendation:
        best_sample: Sample | None = None
        best_similarity = -1.0
        for sample in self._samples_for_goal(goal):
            similarity = workload_similarity(
                workload,
                sample.workload,
                scales=self.feature_scales,
                weights=self.feature_weights,
            )
            if similarity > best_similarity:
                best_similarity = similarity
                best_sample = sample
        covered = best_sample is not None and best_similarity >= self.threshold
        return Recommendation(best_sample if covered else None, best_similarity, covered)

    def nearest_sample(self, workload: Workload, goal: str | None = None) -> tuple[Sample | None, float]:
        best_sample: Sample | None = None
        best_similarity = -1.0
        for sample in self._samples_for_goal(goal):
            similarity = workload_similarity(
                workload,
                sample.workload,
                scales=self.feature_scales,
                weights=self.feature_weights,
            )
            if similarity > best_similarity:
                best_similarity = similarity
                best_sample = sample
        return best_sample, best_similarity

    def coverage_gap(self, workload: Workload, goal: str | None = None) -> float:
        _sample, similarity = self.nearest_sample(workload, goal=goal)
        if similarity < 0:
            return 1.0
        return 1.0 - similarity

    def least_covered(
        self,
        workloads: Iterable[Workload],
        goal: str | None = None,
    ) -> tuple[Workload | None, float]:
        selected: Workload | None = None
        selected_gap = -1.0
        for workload in workloads:
            gap = self.coverage_gap(workload, goal=goal)
            if gap > selected_gap:
                selected = workload
                selected_gap = gap
        return selected, selected_gap

    def _samples_for_goal(self, goal: str | None) -> Iterable[Sample]:
        if goal is None:
            return self.samples
        filtered = [sample for sample in self.samples if sample.goal == goal]
        return filtered or self.samples


def workload_similarity(
    left: Workload,
    right: Workload,
    scales: Sequence[float] = DEFAULT_FEATURE_SCALES,
    weights: Sequence[float] = DEFAULT_FEATURE_WEIGHTS,
) -> float:
    """Similarity in [0, 1] for the paper's workload feature tuple.

    The paper uses inverse feature distances. This normalized form keeps the
    same monotonic behavior while making the threshold stable across units.
    """
    left_vector = left.vector()
    right_vector = right.vector()
    if len(scales) != len(left_vector) or len(weights) != len(left_vector):
        raise ValueError("Feature scales and weights must match workload dimension")

    weighted_score = 0.0
    total_weight = 0.0
    for left_value, right_value, scale, weight in zip(left_vector, right_vector, scales, weights):
        if scale <= 0:
            raise ValueError("Feature scales must be positive")
        normalized_distance = abs(left_value - right_value) / scale
        weighted_score += weight / (1.0 + normalized_distance)
        total_weight += weight
    return weighted_score / total_weight if total_weight else 0.0


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValueError("Vectors must have the same length")
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)
