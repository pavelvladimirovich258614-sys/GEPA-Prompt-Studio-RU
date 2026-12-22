"""Stub model profiles — structure templates, NOT verified claims.

Each stub is marked ProfileStatus.STUB. They define the shape of a profile
for major target-model categories. Before any real use, each profile must be
checked against official documentation (-> DOCUMENTED) and ideally confirmed
by a real generation call (-> TESTED).
"""

from __future__ import annotations

from datetime import date

from .base import InputKind, ModelProfile, ProfileStatus

STUB_PROFILES: tuple[ModelProfile, ...] = (
    # --- Text LLM (chat) ---
    ModelProfile(
        profile_id="stub-text-chat",
        model_id="<chat-model-id>",
        purpose="Universal text prompt optimization target (chat completion).",
        input_kinds=frozenset({InputKind.TEXT}),
        prompt_format="system+user chat messages (OpenAI shape)",
        supported_languages=frozenset({"en", "ru"}),
        composition_rules=(
            "Put role and task in the system message.",
            "Put concrete input data in the user message.",
        ),
        supported_parameters=frozenset({"temperature", "max_tokens", "top_p"}),
        limitations=(
            "No native image/video/audio input unless provider declares it.",
        ),
        negative_prompt_support=False,
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Template for any OpenAI-compatible chat model.",
    ),
    # --- Text-to-image ---
    ModelProfile(
        profile_id="stub-text-to-image",
        model_id="<t2i-model-id>",
        purpose="Image generation from a text prompt.",
        input_kinds=frozenset({InputKind.TEXT}),
        prompt_format="single positive prompt string (+ optional negative prompt)",
        supported_languages=frozenset({"en"}),
        composition_rules=(
            "Order: subject -> attributes -> action -> environment -> style -> technical params.",
            "Prefer concrete visual nouns over abstract concepts.",
        ),
        supported_parameters=frozenset({
            "width", "height", "steps", "guidance_scale", "seed",
        }),
        limitations=(
            "Text rendering inside images is unreliable.",
            "Fine details may require prompt extension (see Qwen prompt_rewrite).",
        ),
        negative_prompt_support=True,
        negative_prompt_notes="Common in diffusion-based models; format differs per model.",
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers Qwen-Image / Flux / SDXL-class models; per-model docs required.",
    ),
    # --- Image editing ---
    ModelProfile(
        profile_id="stub-image-edit",
        model_id="<edit-model-id>",
        purpose="Edit an existing image with a text instruction.",
        input_kinds=frozenset({InputKind.TEXT, InputKind.IMAGE}),
        prompt_format="edit instruction string + reference image",
        supported_languages=frozenset({"en"}),
        composition_rules=(
            "State the change, not the whole scene: 'change X to Y, keep everything else'.",
            "Reference the image region when the model supports masking.",
        ),
        supported_parameters=frozenset({"strength", "guidance_scale", "seed"}),
        limitations=(
            "Identity preservation depends on the model.",
        ),
        negative_prompt_support=False,
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers Qwen-Image-Edit class models.",
    ),
    # --- Text-to-video ---
    ModelProfile(
        profile_id="stub-text-to-video",
        model_id="<t2v-model-id>",
        purpose="Video generation from a text prompt.",
        input_kinds=frozenset({InputKind.TEXT}),
        prompt_format="positive prompt (+ optional negative) with motion/camera description",
        supported_languages=frozenset({"en", "zh"}),
        composition_rules=(
            "Describe subject, then motion, then camera, then environment, then style.",
        ),
        motion_rules=(
            "Use explicit motion verbs with direction and speed.",
            "Name camera moves explicitly (pan, tilt, dolly, zoom, static).",
            "One continuous shot per generation unless the model supports cuts.",
        ),
        supported_parameters=frozenset({
            "width", "height", "num_frames", "fps", "steps", "guidance_scale", "seed",
        }),
        limitations=(
            "Long coherent narratives usually require storyboarding into shots.",
            "Generation is expensive — budget confirmation required before runs.",
        ),
        negative_prompt_support=True,
        negative_prompt_notes="Supported by Wan-class models; syntax per model.",
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers Wan2.2 / CogVideoX / H3-class models; see MULTIMODAL_RESEARCH.md.",
    ),
    # --- Image-to-video (photo animation) ---
    ModelProfile(
        profile_id="stub-image-to-video",
        model_id="<i2v-model-id>",
        purpose="Animate a still image (photo animation / оживление фотографий).",
        input_kinds=frozenset({InputKind.TEXT, InputKind.IMAGE}),
        prompt_format="motion instruction string + reference image",
        supported_languages=frozenset({"en"}),
        composition_rules=(
            "Describe only the motion; the image provides appearance.",
        ),
        motion_rules=(
            "Specify amplitude and speed of motion to avoid artifacts.",
            "Prefer subtle motion for portraits.",
        ),
        supported_parameters=frozenset({"num_frames", "fps", "motion_strength", "seed"}),
        limitations=(
            "Large motion causes deformation artifacts.",
        ),
        negative_prompt_support=True,
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers Wan2.2 I2V / H3 I2VA-class models.",
    ),
    # --- Image captioning (reverse prompt engineering) ---
    ModelProfile(
        profile_id="stub-image-captioning",
        model_id="<vlm-model-id>",
        purpose="Reverse prompt engineering: produce a detailed description/prorompt from an image.",
        input_kinds=frozenset({InputKind.IMAGE, InputKind.TEXT}),
        prompt_format="instruction string + image (VLM chat shape)",
        supported_languages=frozenset({"en", "ru"}),
        composition_rules=(
            "Ask for structured output: subject, attributes, environment, style, camera, lighting.",
        ),
        supported_parameters=frozenset({"temperature", "max_tokens"}),
        limitations=(
            "Descriptions are interpretations, not exact prompt recovery.",
            "Quality depends on the VLM; JoyCaption-class models give diffusion-oriented tags.",
        ),
        negative_prompt_support=False,
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers JoyCaption / CLIP-Interrogator / general VLM approaches.",
    ),
    # --- Audio / music ---
    ModelProfile(
        profile_id="stub-audio-generation",
        model_id="<audio-model-id>",
        purpose="Music / voice / sound-effect generation from text.",
        input_kinds=frozenset({InputKind.TEXT}),
        prompt_format="description string (genre, mood, instruments, duration)",
        supported_languages=frozenset({"en"}),
        composition_rules=(
            "Specify genre, tempo, mood, instrumentation, and duration explicitly.",
        ),
        supported_parameters=frozenset({"duration_seconds", "seed"}),
        limitations=(
            "Fine-grained control varies widely between providers.",
        ),
        negative_prompt_support=False,
        docs_url=None,
        profile_date=date(2026, 12, 23),
        profile_version="0.1.0",
        status=ProfileStatus.STUB,
        notes="Covers music/SFX/voice models; provider-specific.",
    ),
)
