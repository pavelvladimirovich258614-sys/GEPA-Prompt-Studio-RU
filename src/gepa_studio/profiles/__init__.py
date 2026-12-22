"""Model Profile Registry — multimodal model profiles.

A profile describes a TARGET generation/understanding model (not the LLM
provider): allowed inputs, prompt format, composition/motion rules,
parameters, limitations, negative prompt support, doc links, and profile
versioning/date.

Stage 2 delivers the registry architecture plus a few verifiable stub
profiles. Stubs are explicitly marked unverified — they are structure
templates, not claims of tested support.
"""

from .base import InputKind, ModelProfile, ProfileStatus
from .registry import ModelProfileRegistry
from .stubs import STUB_PROFILES

__all__ = [
    "InputKind",
    "ModelProfile",
    "ProfileStatus",
    "ModelProfileRegistry",
    "STUB_PROFILES",
]
