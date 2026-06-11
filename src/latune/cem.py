from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

import numpy as np


@dataclass
class CEMState:
    mean: np.ndarray
    covariance: np.ndarray
    elite: np.ndarray
    elite_score: float | None


class SepCEM:
    """Separable Cross-Entropy Method for numeric configuration search."""

    def __init__(
        self,
        num_params: int,
        scale: float = 0.9,
        mu_init: Iterable[float] | None = None,
        sigma_init: float = 1.0,
        pop_size: int = 32,
        damp: float = 5e-2,
        damp_limit: float = 1e-3,
        parents: int | None = None,
        elitism: bool = True,
        antithetic: bool = False,
        seed: int | None = None,
    ) -> None:
        if num_params <= 0:
            raise ValueError("num_params must be positive")
        if antithetic and pop_size % 2:
            raise ValueError("Population size must be even when antithetic=True")

        self.num_params = num_params
        self.scale = scale
        self.mu = np.zeros(num_params) if mu_init is None else np.array(list(mu_init), dtype=float)
        self.cov = sigma_init * np.ones(num_params)
        self.damp = damp
        self.damp_limit = damp_limit
        self.tau = 0.95
        self.pop_size = pop_size
        self.parents = parents if parents and parents > 0 else pop_size // 2
        self.elitism = elitism
        self.antithetic = antithetic
        self.rng = np.random.default_rng(seed)

        self.elite = np.clip(np.sqrt(sigma_init) * self.rng.random(num_params), -1, 1)
        self.elite_score: float | None = None
        self.weights = np.array([np.log((self.parents + 1) / i) for i in range(1, self.parents + 1)])
        self.weights /= self.weights.sum()

    def ask(self, pop_size: int | None = None) -> np.ndarray:
        pop_size = pop_size or self.pop_size
        if self.antithetic:
            if pop_size % 2:
                raise ValueError("Population size must be even when antithetic=True")
            half = self.rng.standard_normal((pop_size // 2, self.num_params))
            epsilon = np.concatenate([half, -half])
        else:
            epsilon = self.rng.standard_normal((pop_size, self.num_params))

        candidates = self.mu + self.scale * epsilon * np.sqrt(self.cov)
        candidates = np.clip(candidates, -1, 1)
        if self.elitism:
            candidates[-1] = self.elite
        return candidates

    def tell(self, solutions: np.ndarray, scores: Iterable[float]) -> CEMState:
        scores_array = np.asarray(list(scores), dtype=float)
        if len(solutions) != len(scores_array):
            raise ValueError("solutions and scores must have the same length")

        idx_sorted = np.argsort(scores_array)[::-1]
        old_mu = self.mu.copy()
        elites = solutions[idx_sorted[: self.parents]]
        self.damp = self.damp * self.tau + (1 - self.tau) * self.damp_limit
        self.mu = self.weights @ elites

        z = elites - old_mu
        self.cov = (self.weights @ (z * z)) / self.parents + self.damp * np.ones(self.num_params)

        self.elite = solutions[idx_sorted[0]].copy()
        self.elite_score = float(scores_array[idx_sorted[0]])
        return self.state()

    def state(self) -> CEMState:
        return CEMState(
            mean=self.mu.copy(),
            covariance=self.cov.copy(),
            elite=self.elite.copy(),
            elite_score=self.elite_score,
        )

    def get_distrib_params(self) -> tuple[np.ndarray, np.ndarray]:
        return self.mu.copy(), self.cov.copy()

    def get_elite(self) -> tuple[np.ndarray, float | None]:
        return self.elite.copy(), self.elite_score

    def optimize(
        self,
        objective: Callable[[np.ndarray], float],
        iterations: int,
        pop_size: int | None = None,
    ) -> tuple[np.ndarray, float | None]:
        for _ in range(iterations):
            candidates = self.ask(pop_size)
            scores = [objective(candidate) for candidate in candidates]
            self.tell(candidates, scores)
        return self.get_elite()

