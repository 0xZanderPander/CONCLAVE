"""Sphinx's deterministic comparator.

Two briefs are compared on their stance, confidence, risk and evidence quality. ``answered``
against ``cannot_answer`` is a polarity conflict, and confidences further apart than
``confidence_gap`` diverge; either always forces cross review. Briefs merge only when they take
the same stance and sit within tolerance. The merge keeps ONE seat's answer whole -- the less
confident one, A on a tie -- because two answers joined together can contradict each other and
exceed the word cap; the other seat's assumptions, risks, open questions, next steps and missing
evidence are kept, and every axis takes the more cautious value.
"""

from conclave.packs.comparison import ComparisonResult
from conclave.packs.sphinx.config import (
    ResearchComparatorDimension,
    ResearchHardTrigger,
    ResearchPackConfig,
)
from conclave.packs.sphinx.models import ResearchBrief
from conclave.packs.sphinx.vocabulary import CLAIM_LEVEL, AnswerStance

_QUALITY_ORDER = {"insufficient": 0, "weak": 1, "adequate": 2, "strong": 3}
_RISK_ORDER = {"low": 0, "medium": 1, "high": 2}


def _union(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for group in groups for item in group))


def _merged_brief(left: ResearchBrief, right: ResearchBrief) -> ResearchBrief:
    base = right if right.confidence < left.confidence else left
    return base.model_copy(
        update={
            "claims": tuple(dict.fromkeys((*left.claims, *right.claims))),
            "assumptions": _union(left.assumptions, right.assumptions),
            "risks": _union(left.risks, right.risks),
            "open_questions": _union(left.open_questions, right.open_questions),
            "next_steps": _union(left.next_steps, right.next_steps),
            "material": True,
            "risk": max((left.risk, right.risk), key=lambda value: _RISK_ORDER[value]),
            "confidence": min(left.confidence, right.confidence),
            "evidence_quality": min(
                (left.evidence_quality, right.evidence_quality),
                key=lambda value: _QUALITY_ORDER[value],
            ),
            "missing_evidence": _union(left.missing_evidence, right.missing_evidence),
        }
    )


def compare_research_briefs(
    left: ResearchBrief,
    right: ResearchBrief,
    config: ResearchPackConfig,
) -> ComparisonResult:
    comparator = config.comparator
    if left.category == right.category:
        stance_distance = 0.0
    else:
        stance_distance = max(
            0.5, abs(CLAIM_LEVEL[left.category] - CLAIM_LEVEL[right.category]) / 2
        )
    distances = {
        ResearchComparatorDimension.ANSWER_STANCE: stance_distance,
        ResearchComparatorDimension.CONFIDENCE: abs(left.confidence - right.confidence),
        ResearchComparatorDimension.RISK_MATERIALITY: (
            abs(_RISK_ORDER[left.risk] - _RISK_ORDER[right.risk]) / 2
        ),
        ResearchComparatorDimension.EVIDENCE_SUFFICIENCY_QUALITY: (
            abs(_QUALITY_ORDER[left.evidence_quality] - _QUALITY_ORDER[right.evidence_quality]) / 3
        ),
    }
    weighted = sum(comparator.weights[dimension] * value for dimension, value in distances.items())

    triggers: list[ResearchHardTrigger] = []
    if {left.category, right.category} == {AnswerStance.ANSWERED, AnswerStance.CANNOT_ANSWER}:
        triggers.append(ResearchHardTrigger.ANSWER_POLARITY_CONFLICT)
    if abs(left.confidence - right.confidence) >= comparator.confidence_gap:
        triggers.append(ResearchHardTrigger.CONFIDENCE_DIVERGENCE)
    approved = set(comparator.hard_triggers)
    triggers = [trigger for trigger in triggers if trigger in approved]

    merge_compatible = stance_distance == 0
    requires_cross_review = bool(
        triggers or weighted > comparator.tolerance or not merge_compatible
    )
    return ComparisonResult(
        dimension_distances={dimension.value: value for dimension, value in distances.items()},
        weighted_distance=weighted,
        distance=1.0 if triggers else weighted,
        tolerance=comparator.tolerance,
        hard_triggers=tuple(trigger.value for trigger in triggers),
        agreements=tuple(
            dimension.value for dimension, distance in distances.items() if distance == 0
        ),
        disagreements=tuple(
            dimension.value for dimension, distance in distances.items() if distance > 0
        ),
        merge_compatible=merge_compatible,
        requires_cross_review=requires_cross_review,
        merged_assessment=(None if requires_cross_review else _merged_brief(left, right)),
    )
