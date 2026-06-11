from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable


@dataclass
class ParameterProfile:
    name: str
    param_type: str = "numeric"
    importance: float = 0.0
    verified: bool = False
    min_value: float | int | None = None
    max_value: float | int | None = None
    candidates: list[Any] | None = None
    default_value: Any | None = None
    dependence: Any | None = None
    hardware: str | None = None
    semantic: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "ParameterProfile":
        return cls(
            name=payload.get("name", payload.get("param_name")),
            param_type=payload.get("param_type", payload.get("type", "numeric")),
            importance=float(payload.get("importance", 0.0) or 0.0),
            verified=bool(payload.get("verified", False)),
            min_value=payload.get("min_value"),
            max_value=payload.get("max_value"),
            candidates=payload.get("candidates", payload.get("suggested_values")),
            default_value=payload.get("default_value"),
            dependence=payload.get("dependence", payload.get("dependency")),
            hardware=payload.get("hardware"),
            semantic=payload.get("semantic", payload.get("param_info")),
            metadata=payload.get("metadata", {}),
        )

    @property
    def is_numeric(self) -> bool:
        return self.param_type.lower() in {"numeric", "number", "int", "uint", "float", "size"}


class ParameterBank:
    """Persistent hardware-specific parameter bank built by coarse sifting."""

    def __init__(self, profiles: Iterable[ParameterProfile] | None = None) -> None:
        self._profiles: dict[str, ParameterProfile] = {}
        for profile in profiles or []:
            self.add(profile)

    @classmethod
    def from_file(cls, path: str | Path) -> "ParameterBank":
        with Path(path).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        raw_profiles = payload.get("profiles", payload) if isinstance(payload, dict) else payload
        return cls(ParameterProfile.from_mapping(item) for item in raw_profiles)

    def to_file(self, path: str | Path) -> None:
        payload = {"profiles": [asdict(profile) for profile in self.profiles()]}
        with Path(path).open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)

    def add(self, profile: ParameterProfile) -> None:
        if not profile.name:
            raise ValueError("Parameter profile requires a name")
        self._profiles[profile.name] = profile

    def profiles(self) -> list[ParameterProfile]:
        return list(self._profiles.values())

    def selected(self, min_importance: float = 0.0, verified_only: bool = True) -> list[ParameterProfile]:
        return [
            profile
            for profile in self.profiles()
            if profile.importance >= min_importance and (profile.verified or not verified_only)
        ]

    def split(
        self,
        min_importance: float = 0.0,
        verified_only: bool = True,
    ) -> tuple[list[ParameterProfile], list[ParameterProfile]]:
        numeric: list[ParameterProfile] = []
        categorical: list[ParameterProfile] = []
        for profile in self.selected(min_importance=min_importance, verified_only=verified_only):
            if profile.is_numeric:
                numeric.append(profile)
            else:
                categorical.append(profile)
        return numeric, categorical

