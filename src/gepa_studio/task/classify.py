"""Task Classifier: category + expected artifact types.

The catalog is aligned with the EXISTING category catalogs of the project:

- 22 content categories from docs/MULTIMODAL_RESEARCH.md §1 (the studio's
  multimodal task list, same numbering/meaning);
- the service-level `prompt_optimization` category from the Task Classifier
  section of docs/ARCHITECTURE.md (an existing prompt to improve — possible
  within any content category);
- `unknown` — nothing matched; explicitly supported, never guessed.

Classification is honest:
- rule-based scoring is labeled (`analyzer_kind="rule"`);
- one request may legitimately require SEVERAL artifacts (multi-label
  `selected` + union of artifact kinds);
- close top scores are flagged `is_ambiguous` instead of silently choosing;
- zero matches -> `unknown`, not a random category.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Sequence

from .spec import TaskField
from .intent import IntentAnalysis


@dataclass(frozen=True)
class ArtifactKind:
    """Type of the artifact the studio is expected to produce."""

    id: str
    title_ru: str


ARTIFACT_KINDS: dict[str, ArtifactKind] = {
    k.id: k
    for k in (
        ArtifactKind("text_prompt", "текстовый промпт"),
        ArtifactKind("system_prompt", "системный промпт агента"),
        ArtifactKind("skill_md", "навык SKILL.md"),
        ArtifactKind("prompt_chain", "цепочка промптов"),
        ArtifactKind("code", "код"),
        ArtifactKind("image_prompt", "промпт для генерации изображения"),
        ArtifactKind("video_prompt", "промпт для генерации видео"),
        ArtifactKind("audio_prompt", "промпт для генерации аудио"),
        ArtifactKind("document", "документ"),
        ArtifactKind("unknown", "неизвестно"),
    )
}


@dataclass(frozen=True)
class CategoryDef:
    """One category of the catalog, with its rule-based keywords.

    source references the existing project catalog this category comes from.
    support_status mirrors MULTIMODAL_RESEARCH.md §1 (honesty: architecture
    ready / STUB profile / researched — NOT "verified by live call").
    """

    id: str
    title_ru: str
    source: str
    artifact_kinds: tuple[str, ...]
    keywords: tuple[str, ...]          # regex, case-insensitive
    required_fields: tuple[TaskField, ...]
    optional_fields: tuple[TaskField, ...]
    support_status: str = "Архитектура готова (ЭТАП 2)"


_UNIVERSAL_OPTIONAL: tuple[TaskField, ...] = (
    TaskField.CONSTRAINTS, TaskField.EVALUATION_CRITERIA,
)
_FMT_LANG: tuple[TaskField, ...] = (
    TaskField.OUTPUT_FORMAT, TaskField.OUTPUT_LANGUAGE,
)
_FMT_LANG_AUD: tuple[TaskField, ...] = (
    TaskField.OUTPUT_FORMAT, TaskField.OUTPUT_LANGUAGE, TaskField.AUDIENCE,
)

#: 22 content categories — ids and order follow docs/MULTIMODAL_RESEARCH.md §1.
CATEGORY_CATALOG: tuple[CategoryDef, ...] = (
    CategoryDef(
        id="text_prompt", title_ru="Универсальные текстовые промпты",
        source="MULTIMODAL_RESEARCH.md §1 №1", artifact_kinds=("text_prompt",),
        keywords=(r"\bпромпт", r"\bprompt"),
        required_fields=(TaskField.GOAL, TaskField.OUTPUT_FORMAT),
        optional_fields=_FMT_LANG_AUD[1:] + (TaskField.TARGET_MODEL, TaskField.SOURCE_DATA)
        + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="programming", title_ru="Программирование",
        source="MULTIMODAL_RESEARCH.md §1 №2", artifact_kinds=("code",),
        keywords=(
            r"\bpython\b", r"\bjavascript\b", r"\btypescript\b", r"\bsql\b",
            r"\bкод\w*", r"\bскрипт\w*", r"\bфункц\w*", r"\bпрограмм\w*",
            r"\bapi\b", r"\bбаг\w*", r"\bкласс\b", r"\bтест\w*", r"\bрегулярк\w*",
        ),
        required_fields=(TaskField.GOAL, TaskField.SOURCE_DATA, TaskField.OUTPUT_FORMAT),
        optional_fields=(TaskField.AUDIENCE, TaskField.OUTPUT_LANGUAGE,
                         TaskField.TARGET_MODEL) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="agent_system_prompt", title_ru="Системные промпты для ИИ-агентов",
        source="MULTIMODAL_RESEARCH.md §1 №3", artifact_kinds=("system_prompt",),
        keywords=(
            r"системн\w*\s+промпт", r"\bagent\b", r"\bагент\w*",
            r"инструкц\w*\s+для\s+\w+", r"system\s+prompt",
        ),
        required_fields=(TaskField.GOAL, TaskField.OUTPUT_FORMAT, TaskField.AUDIENCE),
        optional_fields=(TaskField.SOURCE_DATA, TaskField.OUTPUT_LANGUAGE,
                         TaskField.TARGET_MODEL) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="skill_md", title_ru="SKILL.md-навыки",
        source="MULTIMODAL_RESEARCH.md §1 №4", artifact_kinds=("skill_md",),
        keywords=(r"skill\.md", r"\bскилл\w*", r"\bнавык\w*"),
        required_fields=(TaskField.GOAL, TaskField.OUTPUT_FORMAT),
        optional_fields=(TaskField.AUDIENCE, TaskField.SOURCE_DATA,
                         TaskField.TARGET_MODEL, TaskField.OUTPUT_LANGUAGE)
        + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="prompt_chain", title_ru="Цепочки промптов",
        source="MULTIMODAL_RESEARCH.md §1 №5", artifact_kinds=("prompt_chain",),
        keywords=(r"цепочк\w*\s+промпт\w*", r"цепочку\s+промптов",
                  r"многошагов\w*", r"\bшаги\s+промпт\w*"),
        required_fields=(TaskField.GOAL, TaskField.SOURCE_DATA),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.TARGET_MODEL)
        + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="marketing", title_ru="Маркетинг",
        source="MULTIMODAL_RESEARCH.md §1 №6", artifact_kinds=("text_prompt",),
        keywords=(
            r"\bмаркетинг\w*", r"\bреклам\w*", r"\bпост\w*", r"\bсоцсет\w*",
            r"\bрассылк\w*", r"\bemail\b", r"\bпродающ\w*", r"\bворонк\w*",
            r"\bслоган\w*", r"\bхедлайн\w*", r"\bбренд\w*", r"текст\s+для\b",
        ),
        required_fields=(TaskField.GOAL, TaskField.AUDIENCE, TaskField.OUTPUT_FORMAT),
        optional_fields=(TaskField.OUTPUT_LANGUAGE, TaskField.TARGET_MODEL,
                         TaskField.SOURCE_DATA) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="website", title_ru="Создание сайтов",
        source="MULTIMODAL_RESEARCH.md §1 №7", artifact_kinds=("code", "text_prompt"),
        keywords=(r"\bсайт\w*", r"\bлендинг\w*", r"\blanding\b",
                  r"веб-страниц\w*", r"\bвеб-интерфейс\w*"),
        required_fields=(TaskField.GOAL, TaskField.AUDIENCE),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="seo", title_ru="SEO",
        source="MULTIMODAL_RESEARCH.md §1 №8", artifact_kinds=("text_prompt",),
        keywords=(r"\bseo\b", r"\bпоисков\w*", r"мета-тег\w*", r"ключев\w*\s+слов\w*",
                  r"\bсниппет\w*"),
        required_fields=(TaskField.GOAL, TaskField.AUDIENCE),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="geo", title_ru="GEO (Generative Engine Optimization)",
        source="MULTIMODAL_RESEARCH.md §1 №9", artifact_kinds=("text_prompt",),
        keywords=(r"\bgeo\b", r"generative\s+engine\s+optimization",
                  r"ai-поиск\w*", r"\bAI\s+поиск\w*"),
        required_fields=(TaskField.GOAL, TaskField.AUDIENCE),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
        support_status="Исследовано (MULTIMODAL_RESEARCH §2.2)",
    ),
    CategoryDef(
        id="analytics", title_ru="Аналитика",
        source="MULTIMODAL_RESEARCH.md §1 №10", artifact_kinds=("text_prompt", "document"),
        keywords=(r"\bаналитик\w*", r"\bдашборд\w*", r"\bметрик\w*",
                  r"\bотчет\w*", r"\bотчёт\w*"),
        required_fields=(TaskField.GOAL, TaskField.SOURCE_DATA),
        optional_fields=_FMT_LANG_AUD + (TaskField.TARGET_MODEL,) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="research", title_ru="Исследования",
        source="MULTIMODAL_RESEARCH.md §1 №11", artifact_kinds=("document", "text_prompt"),
        keywords=(r"\bисследован\w*", r"анализ\s+рынка", r"\bконкурент\w*",
                  r"\bобзор\b", r"\bизучи\b"),
        required_fields=(TaskField.GOAL,),
        optional_fields=_FMT_LANG_AUD + (TaskField.SOURCE_DATA, TaskField.TARGET_MODEL)
        + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="presentations", title_ru="Презентации",
        source="MULTIMODAL_RESEARCH.md §1 №12", artifact_kinds=("document", "text_prompt"),
        keywords=(r"\bпрезентац\w*", r"\bслайд\w*", r"\bдоклад\b"),
        required_fields=(TaskField.GOAL, TaskField.AUDIENCE),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
    ),
    CategoryDef(
        id="photo_generation", title_ru="Генерация фотографий",
        source="MULTIMODAL_RESEARCH.md §1 №13", artifact_kinds=("image_prompt",),
        keywords=(
            r"промпт\s+для\s+генерации\s+(?:изображени\w*|картинк\w*)",
            r"\bизображени\w*", r"\bкартинк\w*", r"\bфото\w*", r"\bиллюстрац\w*",
            r"\bmidjourney\b", r"\bdall-?e\b", r"stable\s+diffusion", r"\bflux\b",
        ),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.SOURCE_DATA)
        + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="photo_editing", title_ru="Редактирование фотографий",
        source="MULTIMODAL_RESEARCH.md §1 №14", artifact_kinds=("image_prompt",),
        keywords=(r"редактир\w*\s+(?:фото|изображени\w*)", r"\bретушь\b",
                  r"измен\w*\s+изображени\w*"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="reverse_from_photo", title_ru="Обратный промпт-инжиниринг по фото",
        source="MULTIMODAL_RESEARCH.md §1 №15", artifact_kinds=("image_prompt", "text_prompt"),
        keywords=(r"обратн\w*\s+промпт\w*.{0,30}фото", r"по\s+(?:этому\s+)?фото",
                  r"из\s+(?:этого\s+)?фото"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="reference_analysis", title_ru="Анализ референсов",
        source="MULTIMODAL_RESEARCH.md §1 №16", artifact_kinds=("text_prompt",),
        keywords=(r"\bреференс\w*", r"анализ\w*\s+референс\w*"),
        required_fields=(TaskField.GOAL, TaskField.SOURCE_DATA),
        optional_fields=_FMT_LANG_AUD[1:] + (TaskField.OUTPUT_FORMAT, TaskField.TARGET_MODEL)
        + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="video_generation", title_ru="Генерация видео",
        source="MULTIMODAL_RESEARCH.md §1 №17", artifact_kinds=("video_prompt",),
        keywords=(r"\bвидео\w*", r"\bsora\b", r"\bveo\b", r"видеопромпт\w*"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.SOURCE_DATA)
        + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="photo_animation", title_ru="Оживление фотографий",
        source="MULTIMODAL_RESEARCH.md §1 №18", artifact_kinds=("video_prompt",),
        keywords=(r"\bоживи\b", r"\bоживлени\w*", r"анимируй\s+фото"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="reverse_from_video", title_ru="Обратный промпт-инжиниринг по видео",
        source="MULTIMODAL_RESEARCH.md §1 №19", artifact_kinds=("video_prompt", "text_prompt"),
        keywords=(r"обратн\w*\s+промпт\w*.{0,30}видео", r"по\s+(?:этому\s+)?видео",
                  r"из\s+(?:этого\s+)?видео"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.SOURCE_DATA,) + _UNIVERSAL_OPTIONAL,
        support_status="Исследовано, профиля нет",
    ),
    CategoryDef(
        id="storyboard", title_ru="Раскадровка (storyboard)",
        source="MULTIMODAL_RESEARCH.md §1 №20", artifact_kinds=("text_prompt", "document"),
        keywords=(r"\bраскадровк\w*", r"\bсториборд\w*", r"\bstoryboard\b",
                  r"сценарий\s+видео"),
        required_fields=(TaskField.GOAL,),
        optional_fields=_FMT_LANG_AUD + (TaskField.TARGET_MODEL,) + _UNIVERSAL_OPTIONAL,
        support_status="Методики исследованы (TIDE, H3)",
    ),
    CategoryDef(
        id="music", title_ru="Музыка",
        source="MULTIMODAL_RESEARCH.md §1 №21", artifact_kinds=("audio_prompt",),
        keywords=(r"\bмузык\w*", r"\bтрек\w*", r"\bмелоди\w*", r"\bsuno\b"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.SOURCE_DATA)
        + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    CategoryDef(
        id="voice_sfx", title_ru="Голос и звуковые эффекты",
        source="MULTIMODAL_RESEARCH.md §1 №22", artifact_kinds=("audio_prompt",),
        keywords=(r"\bголос\w*", r"\bозвучк\w*", r"\bзвуков\w*", r"\bsfx\b",
                  r"\bаудио\b"),
        required_fields=(TaskField.GOAL, TaskField.TARGET_MODEL),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.SOURCE_DATA)
        + _UNIVERSAL_OPTIONAL,
        support_status="Профиль-заготовка (STUB)",
    ),
    # Service-level category from ARCHITECTURE.md (Task Classifier section):
    # an existing prompt to improve, possible within any content category.
    CategoryDef(
        id="prompt_optimization", title_ru="Оптимизация существующего промпта",
        source="ARCHITECTURE.md, Task Classifier", artifact_kinds=("text_prompt",),
        keywords=(r"оптимизируй\s+промпт", r"оптимизация\s+промпта",
                  r"улучши\s+промпт", r"перепиши\s+промпт",
                  r"есть\s+промпт\b"),
        required_fields=(TaskField.GOAL, TaskField.SOURCE_DATA),
        optional_fields=_FMT_LANG + (TaskField.AUDIENCE, TaskField.TARGET_MODEL)
        + _UNIVERSAL_OPTIONAL,
    ),
    # Service-level fallback: nothing matched. Never scored (no keywords);
    # its required fields drive the clarification of vague requests.
    CategoryDef(
        id="unknown", title_ru="Не определено",
        source="ARCHITECTURE.md, Task Classifier (unknown)",
        artifact_kinds=("unknown",),
        keywords=(),
        required_fields=(TaskField.GOAL, TaskField.OUTPUT_FORMAT),
        optional_fields=(TaskField.AUDIENCE, TaskField.SOURCE_DATA,
                         TaskField.TARGET_MODEL, TaskField.OUTPUT_LANGUAGE)
        + _UNIVERSAL_OPTIONAL,
    ),
)

CATEGORY_BY_ID: dict[str, CategoryDef] = {c.id: c for c in CATEGORY_CATALOG}

#: Fallback category when nothing matches.
UNKNOWN_CATEGORY = "unknown"

#: Categories whose score is within this distance of the top score are
#: considered co-first -> ambiguous (unless one is clearly above).
AMBIGUITY_EPSILON = 0.5

#: Multi-label selection: categories with score >= MULTI_LABEL_RATIO * top.
MULTI_LABEL_RATIO = 0.5

#: Close-top threshold: a top score below this is too weak to be confident.
LOW_CONFIDENCE_SCORE = 2.0


@dataclass(frozen=True)
class CategoryScore:
    category_id: str
    score: float


@dataclass(frozen=True)
class TaskClassification:
    """Classification result: primary + all candidates + artifacts.

    selected — categories whose required fields and artifacts apply
               (multi-label: one request may need several artifacts);
    is_ambiguous — top scores too close to silently choose one;
    confidence — honest self-assessment of the rule classifier.
    """

    primary: str
    scores: tuple[CategoryScore, ...]
    selected: tuple[str, ...]
    artifacts: tuple[str, ...]
    is_ambiguous: bool
    ambiguity_between: tuple[str, ...]
    confidence: str
    analyzer_kind: str
    category_resolved_by: str = ""

    @property
    def required_fields(self) -> tuple[TaskField, ...]:
        """Union of required fields over selected categories (+ universal goal)."""
        fields: list[TaskField] = [TaskField.GOAL]
        for cid in self.selected:
            category = CATEGORY_BY_ID.get(cid)
            if category is None:
                continue
            for f in category.required_fields:
                if f not in fields:
                    fields.append(f)
        return tuple(fields)

    @property
    def optional_fields(self) -> tuple[TaskField, ...]:
        fields: list[TaskField] = []
        for cid in self.selected:
            category = CATEGORY_BY_ID.get(cid)
            if category is None:
                continue
            for f in category.optional_fields:
                if f not in fields:
                    fields.append(f)
        return tuple(fields)


class RuleTaskClassifier:
    """Deterministic keyword/stem classifier over the project category catalog.

    kind="rule". Supports unknown (no match) and ambiguous (close top scores)
    outcomes, and multi-label selection when one request asks for several
    artifacts.
    """

    kind = "rule"

    def classify(self, request: str) -> TaskClassification:
        if not isinstance(request, str) or not request.strip():
            raise ValueError("Request must be a non-empty string")
        scored: list[CategoryScore] = []
        for category in CATEGORY_CATALOG:
            score = self._score(request, category.keywords)
            if score > 0:
                scored.append(CategoryScore(category.id, float(score)))
        scored.sort(key=lambda s: (-s.score, s.category_id))

        if not scored:
            return TaskClassification(
                primary=UNKNOWN_CATEGORY,
                scores=(),
                selected=(UNKNOWN_CATEGORY,),
                artifacts=(ARTIFACT_KINDS["unknown"].id,),
                is_ambiguous=False,
                ambiguity_between=(),
                confidence="unknown",
                analyzer_kind=self.kind,
            )

        top = scored[0]
        top_tier = [s for s in scored if s.score >= top.score - AMBIGUITY_EPSILON]
        is_ambiguous = len(top_tier) > 1
        selected = tuple(
            s.category_id
            for s in scored
            if s.score >= top.score * MULTI_LABEL_RATIO
        )
        artifacts: list[str] = []
        for cid in selected:
            for aid in CATEGORY_BY_ID[cid].artifact_kinds:
                if aid not in artifacts:
                    artifacts.append(aid)
        if is_ambiguous:
            confidence = "low"
        elif top.score < LOW_CONFIDENCE_SCORE:
            confidence = "medium"
        else:
            confidence = "high"
        return TaskClassification(
            primary=top.category_id,
            scores=tuple(scored),
            selected=selected,
            artifacts=tuple(artifacts),
            is_ambiguous=is_ambiguous,
            ambiguity_between=tuple(s.category_id for s in top_tier),
            confidence=confidence,
            analyzer_kind=self.kind,
        )

    @staticmethod
    def _score(request: str, keywords: Sequence[str]) -> int:
        score = 0
        for keyword in keywords:
            # Multi-word / more specific patterns weigh more. Keywords use
            # regex: a pattern with \s+ has no literal space, so both are
            # checked.
            weight = 2 if (" " in keyword or "\\s" in keyword or "." in keyword) else 1
            if re.search(keyword, request, re.IGNORECASE):
                score += weight
        return score


def resolve_ambiguity(
    classification: TaskClassification, chosen: Sequence[str], *, by: str
) -> TaskClassification:
    """Return a classification narrowed to the user-chosen categories.

    `chosen` must be a non-empty subset of the ambiguity candidates; it may
    contain several ids (the user confirms several artifacts at once).
    """
    candidates = set(classification.ambiguity_between) or {classification.primary}
    unknown = [c for c in chosen if c not in candidates]
    if unknown:
        raise ValueError(f"Category is not among the candidates: {unknown!r}")
    if not chosen:
        raise ValueError("Chosen categories must not be empty")
    selected = tuple(dict.fromkeys(chosen))
    artifacts: list[str] = []
    for cid in selected:
        for aid in CATEGORY_BY_ID[cid].artifact_kinds:
            if aid not in artifacts:
                artifacts.append(aid)
    return TaskClassification(
        primary=selected[0],
        scores=classification.scores,
        selected=selected,
        artifacts=tuple(artifacts),
        is_ambiguous=False,
        ambiguity_between=(),
        confidence=classification.confidence,
        analyzer_kind=classification.analyzer_kind,
        category_resolved_by=by,
    )


def reclassify_from_answer(answer_text: str, analyzer_kind: str) -> Optional[TaskClassification]:
    """Classify a free-text category answer; None when still unknown."""
    if not isinstance(answer_text, str) or not answer_text.strip():
        return None
    classification = RuleTaskClassifier().classify(answer_text)
    if classification.primary == UNKNOWN_CATEGORY:
        return None
    return TaskClassification(
        primary=classification.primary,
        scores=classification.scores,
        selected=classification.selected,
        artifacts=classification.artifacts,
        is_ambiguous=False,
        ambiguity_between=(),
        confidence=classification.confidence,
        analyzer_kind=analyzer_kind,
        category_resolved_by="answer",
    )
