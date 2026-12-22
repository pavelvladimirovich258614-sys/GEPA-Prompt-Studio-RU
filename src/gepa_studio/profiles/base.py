"""Model profile data model."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Optional


class InputKind(str, Enum):
    """Kinds of input a target model accepts."""

    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    DOCUMENT = "document"


class ProfileStatus(str, Enum):
    """Verification status of a profile.

    STUB       — structure template, fields not verified against docs.
    DOCUMENTED — fields checked against official documentation.
    TESTED     — fields confirmed by a real generation call.
    """

    STUB = "STUB"
    DOCUMENTED = "DOCUMENTED"
    TESTED = "TESTED"


@dataclass(frozen=True)
class ModelProfile:
    """Describes one target model for prompt composition.

    All fields are declarations; `status` states how they were verified.
    """

    profile_id: str
    model_id: str
    purpose: str
    # Inputs
    input_kinds: frozenset[InputKind]
    prompt_format: str
    supported_languages: frozenset[str]
    # Composition rules
    composition_rules: tuple[str, ...] = ()
    motion_rules: tuple[str, ...] = ()
    # Parameters
    supported_parameters: frozenset[str] = frozenset()
    limitations: tuple[str, ...] = ()
    negative_prompt_support: bool = False
    negative_prompt_notes: str = ""
    # References and versioning
    docs_url: Optional[str] = None
    profile_date: date = field(default_factory=date.today)
    profile_version: str = "0.1.0"
    status: ProfileStatus = ProfileStatus.STUB
    notes: str = ""

    def validate(self) -> list[str]:
        """Return a list of structural problems (empty = structurally valid)."""
        problems: list[str] = []
        if not self.profile_id:
            problems.append("profile_id is empty")
        if not self.model_id:
            problems.append("model_id is empty")
        if not self.purpose:
            problems.append("purpose is empty")
        if not self.input_kinds:
            problems.append("input_kinds is empty")
        if not self.prompt_format:
            problems.append("prompt_format is empty")
        if not self.supported_languages:
            problems.append("supported_languages is empty")
        if self.status is ProfileStatus.TESTED and not self.docs_url:
            problems.append("TESTED profile must reference docs_url")
        return problems
