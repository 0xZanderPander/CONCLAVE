"""Sphinx pack configuration: pinned, content-hashed, recorded per session."""

import hashlib
import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from conclave.packs.sphinx.vocabulary import AnswerStance

TASK_PACK_REF = "research-question/v1"


class ResearchComparatorDimension(StrEnum):
    ANSWER_STANCE = "answer_stance"
    CONFIDENCE = "confidence"
    RISK_MATERIALITY = "risk_materiality"
    EVIDENCE_SUFFICIENCY_QUALITY = "evidence_sufficiency_quality"


class ResearchHardTrigger(StrEnum):
    ANSWER_POLARITY_CONFLICT = "answer_polarity_conflict"
    CONFIDENCE_DIVERGENCE = "confidence_divergence"


class ResearchComparator(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(min_length=1)
    tolerance: float = Field(ge=0, le=1)
    weights: dict[ResearchComparatorDimension, float]
    hard_triggers: tuple[ResearchHardTrigger, ...]
    confidence_gap: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def validate_weights(self) -> "ResearchComparator":
        if set(self.weights) != set(ResearchComparatorDimension):
            raise ValueError("comparator must weight every registered dimension")
        if abs(sum(self.weights.values()) - 1.0) > 1e-12:
            raise ValueError("comparator weights must total 1.0")
        if len(self.hard_triggers) != len(set(self.hard_triggers)):
            raise ValueError("hard triggers must be unique")
        return self


class ResearchPackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_pack_ref: str = Field(min_length=1)
    brief_version: str = Field(min_length=1)
    allowed_stances: frozenset[AnswerStance]
    comparator: ResearchComparator
    min_material_words: int = Field(ge=1)
    max_request_age_hours: float = Field(gt=0)
    max_answer_words: int = Field(ge=50)

    @model_validator(mode="after")
    def validate_binding(self) -> "ResearchPackConfig":
        if self.comparator.profile != self.task_pack_ref:
            raise ValueError("comparator profile must match task-pack reference")
        if not self.allowed_stances:
            raise ValueError("pack must allow at least one stance")
        return self

    def revision_document(self) -> dict[str, object]:
        return {
            "task_pack_ref": self.task_pack_ref,
            "brief_version": self.brief_version,
            "allowed_stances": sorted(value.value for value in self.allowed_stances),
            "comparator": {
                "profile": self.comparator.profile,
                "tolerance": self.comparator.tolerance,
                "weights": {
                    key.value: value for key, value in sorted(self.comparator.weights.items())
                },
                "hard_triggers": [trigger.value for trigger in self.comparator.hard_triggers],
                "confidence_gap": self.comparator.confidence_gap,
            },
            "min_material_words": self.min_material_words,
            "max_request_age_hours": self.max_request_age_hours,
            "max_answer_words": self.max_answer_words,
        }

    @property
    def content_hash(self) -> str:
        encoded = json.dumps(
            self.revision_document(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def default_config() -> ResearchPackConfig:
    return ResearchPackConfig(
        task_pack_ref=TASK_PACK_REF,
        brief_version="research-brief/v1",
        allowed_stances=frozenset(AnswerStance),
        comparator=ResearchComparator(
            profile=TASK_PACK_REF,
            tolerance=0.25,
            weights={
                ResearchComparatorDimension.ANSWER_STANCE: 0.4,
                ResearchComparatorDimension.CONFIDENCE: 0.2,
                ResearchComparatorDimension.RISK_MATERIALITY: 0.2,
                ResearchComparatorDimension.EVIDENCE_SUFFICIENCY_QUALITY: 0.2,
            },
            hard_triggers=(
                ResearchHardTrigger.ANSWER_POLARITY_CONFLICT,
                ResearchHardTrigger.CONFIDENCE_DIVERGENCE,
            ),
            confidence_gap=0.4,
        ),
        min_material_words=20,
        max_request_age_hours=24 * 7,
        max_answer_words=400,
    )
