"""Registry for model profiles."""

from __future__ import annotations

from typing import Optional

from ..errors import UnknownModelError
from .base import InputKind, ModelProfile, ProfileStatus


class ModelProfileRegistry:
    """In-memory registry of model profiles with validation on register."""

    def __init__(self):
        self._profiles: dict[str, ModelProfile] = {}

    def register(self, profile: ModelProfile) -> None:
        problems = profile.validate()
        if problems:
            raise ValueError(
                f"Invalid profile '{profile.profile_id}': " + "; ".join(problems)
            )
        self._profiles[profile.profile_id] = profile

    def get(self, profile_id: str) -> ModelProfile:
        if profile_id not in self._profiles:
            raise UnknownModelError(
                f"Unknown profile '{profile_id}'. "
                f"Registered: {sorted(self._profiles)}"
            )
        return self._profiles[profile_id]

    def find_by_model(self, model_id: str) -> list[ModelProfile]:
        return [p for p in self._profiles.values() if p.model_id == model_id]

    def find_by_input(self, kind: InputKind) -> list[ModelProfile]:
        return [p for p in self._profiles.values() if kind in p.input_kinds]

    def all(self) -> list[ModelProfile]:
        return list(self._profiles.values())

    def by_status(self, status: ProfileStatus) -> list[ModelProfile]:
        return [p for p in self._profiles.values() if p.status is status]

    def summary(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for p in self._profiles.values():
            key = p.status.value
            result[key] = result.get(key, 0) + 1
        return result
