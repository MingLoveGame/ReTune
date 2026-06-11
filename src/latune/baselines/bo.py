from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from latune.actions import ParameterSpace


@dataclass
class BayesianOptimizer:
    knob_path: str | Path
    seed: int = 1

    def __post_init__(self) -> None:
        self.parameter_space = ParameterSpace.from_file(self.knob_path)

    def build_search_space(self):
        try:
            from ConfigSpace import ConfigurationSpace, UniformFloatHyperparameter, UniformIntegerHyperparameter
        except ImportError as exc:
            raise RuntimeError("Install ConfigSpace and smac to use the BO baseline") from exc

        space = ConfigurationSpace(seed=self.seed)
        for name, parameter in self.parameter_space.parameters.items():
            if parameter.min_value is None or parameter.max_value is None:
                continue
            if parameter.type_name == "float":
                hyperparameter = UniformFloatHyperparameter(
                    name,
                    lower=float(parameter.min_value),
                    upper=float(parameter.max_value),
                    default_value=float(parameter.default_value),
                )
            else:
                hyperparameter = UniformIntegerHyperparameter(
                    name,
                    lower=int(parameter.min_value),
                    upper=int(parameter.max_value),
                    default_value=int(parameter.default_value),
                )
            space.add(hyperparameter)
        return space

    def optimize(
        self,
        name: str,
        trials_number: int,
        initial_config_number: int,
        evaluation: Callable,
    ) -> None:
        try:
            from smac import HyperparameterOptimizationFacade, Scenario, initial_design
        except ImportError as exc:
            raise RuntimeError("Install smac to use the BO baseline") from exc

        scenario = Scenario(
            configspace=self.build_search_space(),
            name=name,
            deterministic=True,
            n_trials=trials_number,
            seed=self.seed,
        )
        init_design = initial_design.LatinHypercubeInitialDesign(
            scenario,
            n_configs=initial_config_number,
            max_ratio=0.8,
        )
        smac = HyperparameterOptimizationFacade(
            scenario=scenario,
            initial_design=init_design,
            target_function=evaluation,
            overwrite=True,
        )
        smac.optimize()

