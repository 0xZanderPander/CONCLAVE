"""Sphinx's deterministic comparator.

Two briefs are compared on their stance, confidence, risk and evidence quality. ``answered``
against ``cannot_answer`` is a polarity conflict, and confidences further apart than
``confidence_gap`` diverge; both are recorded as hard triggers.

The comparator NEVER merges two briefs. Matching stances, confidence and evidence quality say
nothing about whether the two answers agree -- two ``answered`` briefs can give opposite answers
-- and agreement between two free-text answers can't be established deterministically. So every
pair goes to cross review and then to reviewer C, who judges the answers themselves (select A,
select B, or a resolution). The distances are still recorded, as a description of the pair.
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
        # Never merged: answer agreement is for the panel to establish, not the comparator.
        merge_compatible=False,
        requires_cross_review=True,
        merged_assessment=None,
    )
