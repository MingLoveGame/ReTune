from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


TYPE_CASTERS: dict[str, Callable[[Any], Any]] = {
    "int": int,
    "uint": int,
    "size": int,
    "float": float,
    "str": str,
    "bool": lambda value: value if isinstance(value, bool) else str(value).lower() == "true",
}


@dataclass
class Parameter:
    name: str
    min_value: float | int | None
    max_value: float | int | None
    default_value: float | int | str | bool
    type_name: str
    runtime_update: bool = False
    value: float | int | str | bool | None = None
    best_value: float | int | str | bool | None = None

    @classmethod
    def from_mapping(cls, name: str, payload: Mapping[str, Any]) -> "Parameter":
        return cls(
            name=name,
            min_value=payload.get("min_value"),
            max_value=payload.get("max_value"),
            default_value=payload["default_value"],
            type_name=payload.get("type", "str"),
            runtime_update=bool(payload.get("Can update at runtime", payload.get("runtime_update", False))),
            value=payload.get("value", payload.get("default_value")),
            best_value=payload.get("best_value"),
        )

    @property
    def caster(self) -> Callable[[Any], Any]:
        try:
            return TYPE_CASTERS[self.type_name]
        except KeyError as exc:
            raise ValueError(f"Unsupported parameter type for {self.name}: {self.type_name}") from exc

    def cast(self, value: Any) -> Any:
        return self.caster(value)

    def clamp(self, value: float | int) -> float | int:
        if self.min_value is not None and value < self.min_value:
            value = self.min_value
        if self.max_value is not None and value > self.max_value:
            value = self.max_value
        return value

    def denormalize(self, action: float) -> Any:
        """Map a CEM action in [-1, 1] to the parameter value range."""
        if self.min_value is None or self.max_value is None:
            raise ValueError(f"{self.name} needs min_value and max_value for numeric tuning")
        action = max(-1.0, min(1.0, float(action)))
        default = float(self.default_value)
        if action > 0:
            raw = default + action * (float(self.max_value) - default)
        else:
            raw = default + action * (default - float(self.min_value))
        return self.cast(self._apply_special_rules(self.clamp(raw)))

    def _apply_special_rules(self, value: float | int) -> float | int:
        if self.name == "bluefs_alloc_size":
            value = int(value)
            mod = value % 4096
            return value - mod + (4096 if mod > 2048 else 0)
        if self.name == "bluefs_shared_alloc_size":
            value = int(value)
            if value <= 0:
                return 1
            return 2 ** int(math.log2(value))
        if self.name == "bluestore_prefer_deferred_size" and value == 0:
            return 1
        return value

    def to_json(self) -> dict[str, Any]:
        return {
            "min_value": self.min_value,
            "max_value": self.max_value,
            "default_value": self.default_value,
            "type": self.type_name,
            "Can update at runtime": self.runtime_update,
            "best_value": self.best_value,
            "value": self.value,
        }


class ParameterSpace:
    def __init__(self, parameters: Mapping[str, Parameter]):
        self.parameters = dict(parameters)

    @classmethod
    def from_file(cls, path: str | Path) -> "ParameterSpace":
        with Path(path).open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return cls({name: Parameter.from_mapping(name, payload) for name, payload in data.items()})

    def to_file(self, path: str | Path) -> None:
        data = {name: parameter.to_json() for name, parameter in self.parameters.items()}
        with Path(path).open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)

    @property
    def names(self) -> list[str]:
        return list(self.parameters.keys())

    def defaults(self) -> dict[str, Any]:
        return {name: parameter.default_value for name, parameter in self.parameters.items()}

    def vector_to_config(self, action: list[float] | tuple[float, ...]) -> dict[str, Any]:
        if len(action) != len(self.parameters):
            raise ValueError(f"Action length {len(action)} != parameter count {len(self.parameters)}")
        return {
            name: self.parameters[name].denormalize(action_value)
            for name, action_value in zip(self.names, action)
        }

    def bounds(self) -> dict[str, tuple[float | int | None, float | int | None]]:
        return {name: (parameter.min_value, parameter.max_value) for name, parameter in self.parameters.items()}

