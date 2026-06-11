from __future__ import annotations

import numpy as np

from common.logging_utils import get_logger

LOGGER = get_logger(__name__)


class SepCEM:
    """Separable cross-entropy method optimizer."""

    def __init__(
        self,
        num_params,
        scale,
        mu_init=None,
        sigma_init=1,
        pop_size=256,
        damp=5e-2,
        damp_limit=1e-3,
        parents=None,
        elitism=False,
        antithetic=False,
    ):
        self.num_params = num_params
        self.scale = scale
        self.mu = np.zeros(self.num_params) if mu_init is None else np.array(mu_init)
        self.sigma = sigma_init
        self.damp = damp
        self.damp_limit = damp_limit
        self.tau = 0.95
        self.cov = self.sigma * np.ones(self.num_params)

        self.elitism = elitism
        self.elite = np.sqrt(self.sigma) * np.random.rand(self.num_params)
        self.elite_score = None

        self.pop_size = pop_size
        self.antithetic = antithetic
        if self.antithetic:
            assert self.pop_size % 2 == 0, "Population size must be even"

        self.parents = pop_size // 2 if parents is None or parents <= 0 else parents
        self.weights = np.array([np.log((self.parents + 1) / i) for i in range(1, self.parents + 1)])
        self.weights /= self.weights.sum()

    def ask(self, pop_size):
        """Return sampled candidate parameter vectors."""
        if self.antithetic and not pop_size % 2:
            epsilon_half = np.random.randn(pop_size // 2, self.num_params)
            epsilon = np.concatenate([epsilon_half, -epsilon_half])
        else:
            epsilon = np.random.randn(pop_size, self.num_params)

        inds = self.mu + self.scale * epsilon * np.sqrt(self.cov)
        inds = np.clip(inds, -1, 1)
        if self.elitism:
            inds[-1] = self.elite
        return inds

    def tell(self, solutions, scores):
        """Update the sampling distribution from candidate scores."""
        scores = np.array(scores)
        scores *= -1
        idx_sorted = np.argsort(scores)

        old_mu = self.mu
        self.damp = self.damp * self.tau + (1 - self.tau) * self.damp_limit
        self.mu = self.weights @ solutions[idx_sorted[: self.parents]]

        z = solutions[idx_sorted[: self.parents]] - old_mu
        self.cov = 1 / self.parents * self.weights @ (z * z) + self.damp * np.ones(self.num_params)

        self.elite = solutions[idx_sorted[0]]
        self.elite_score = scores[idx_sorted[0]]
        LOGGER.debug("elite=%s score=%s", self.elite, self.elite_score)
        LOGGER.debug("mu=%s cov=%s", self.mu, self.cov)

    def get_distrib_params(self):
        """Return copies of the current distribution mean and covariance."""
        return np.copy(self.mu), np.copy(self.cov)

    def get_elite(self):
        return self.elite, self.elite_score
