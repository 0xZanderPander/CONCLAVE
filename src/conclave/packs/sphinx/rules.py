"""Sphinx request binding, eligibility and reviewer-output validation.

Everything the engine accepts from a model for a research question passes through here, and the
rules are recomputed by Conclave rather than trusted from the model: stance in the allowed set,
every finding a structured claim citing the immutable snapshot, a finding from the models' own
knowledge marked as an inference with how else it could be, the answer inside the word cap, and
``material`` forced to ``True`` so no brief auto-resolves without the panel.
"""

from datetime import datetime
from typing import Any

from conclave.contracts.errors import ContractValidationError
from conclave.packs.base import RequestEligibility, RequestMateriality
from conclave.packs.claims import AssessmentClaim, validate_evidence_references
from conclave.packs.sphinx.config import ResearchPackConfig
from conclave.packs.sphinx.models import (
    ResearchBrief,
    ResearchCrossReviewResponse,
    ResearchJudgment,
)
from conclave.packs.sphinx.vocabulary import AnswerStance

EVIDENCE_REFERENCE_ROOTS = frozenset({"sections"})
"""A finding cites the question (sections.goal), the material (sections.evidence) or context."""

_MATERIAL_ROOT = "sections.evidence"

_SAFE_FALLBACK_STANCES = {AnswerStance.CANNOT_ANSWER, AnswerStance.PARTIAL}


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _word_count(text: str) -> int:
    return len(text.split())


def validate_binding(config: ResearchPackConfig, document: dict[str, Any]) -> None:
    comparator = document["comparator"]
    if comparator["profile"] != config.comparator.profile:
        raise ContractValidationError("comparator profile does not match task pack")
    if abs(float(comparator["tolerance"]) - config.comparator.tolerance) > 1e-12:
        raise ContractValidationError(
            "request comparator tolerance does not match the registered task-pack version"
        )
    requested = {AnswerStance(value) for value in document["allowed_recommendations"]}
    unknown = requested - config.allowed_stances
    if unknown:
        raise ContractValidationError(
            f"request contains unregistered stances: {sorted(value.value for value in unknown)!r}"
        )
    if document["sections"]["policy"].get("brief_version") != config.brief_version:
        raise ContractValidationError("request brief_version does not match task pack")


def evaluate_eligibility(
    config: ResearchPackConfig,
    document: dict[str, Any],
) -> RequestEligibility:
    requested_at = _timestamp(document["sections"]["context"]["requested_at"])
    due_at = _timestamp(document["review_trigger"]["due_at"])
    if requested_at > due_at:
        raise ContractValidationError("the question was recorded after the review trigger")
    age_hours = (due_at - requested_at).total_seconds() / 3600

    reasons: list[str] = []
    review_eligible = True
    if age_hours > config.max_request_age_hours:
        review_eligible = False
        reasons.append("stale_request")

    quality = document["quality"]
    total_words = quality["total_words"]
    if isinstance(total_words, bool) or not isinstance(total_words, int) or total_words < 0:
        raise ContractValidationError("quality.total_words must be a non-negative integer")
    material_words = sum(
        _word_count(value)
        for value in document["sections"]["evidence"].values()
        if isinstance(value, str)
    )
    if total_words != material_words:
        raise ContractValidationError(
            "quality.total_words conflicts with the supplied material word count"
        )
    if total_words < config.min_material_words:
        review_eligible = False
        reasons.append("material_too_short")
    if quality.get("gate", {}).get("passed") is False:
        review_eligible = False
        reasons.append("gate_rejected")

    # Every research question is material: the panel always convenes.
    return RequestEligibility(
        review_eligible=review_eligible,
        optimization_eligible=True,
        reasons=tuple(reasons),
        observed_at=requested_at,
        evidence_age_hours=age_hours,
        materiality=RequestMateriality(sufficient_volume=True, cpa_deviation=None, material=True),
    )


def answer_word_limit(config: ResearchPackConfig, document: dict[str, Any]) -> int:
    """The tighter of the pack ceiling and the caller's declared policy limit."""

    declared = document["sections"]["policy"].get("max_answer_words")
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 1:
        return config.max_answer_words
    return min(config.max_answer_words, declared)


def normalize_assessment(brief: ResearchBrief) -> ResearchBrief:
    return brief.model_copy(update={"material": True})


def normalize_judgment(judgment: ResearchJudgment) -> ResearchJudgment:
    if judgment.resolution_assessment is None:
        return judgment
    return judgment.model_copy(
        update={"resolution_assessment": normalize_assessment(judgment.resolution_assessment)}
    )


def _validate_findings(document: dict[str, Any], brief: ResearchBrief) -> None:
    if not brief.claims:
        raise ContractValidationError("a research brief requires at least one structured finding")
    for claim in brief.claims:
        if not isinstance(claim, AssessmentClaim):
            raise ContractValidationError("research brief findings must be structured")
        if claim.claim_id is None:
            raise ContractValidationError("research brief finding is missing its Conclave ID")
        label = f"finding {claim.claim_id!r}"
        if not claim.evidence_references:
            raise ContractValidationError(f"{label} has no evidence references")
        validate_evidence_references(
            document,
            claim.evidence_references,
            label=label,
            allowed_roots=EVIDENCE_REFERENCE_ROOTS,
        )
        cites_material = any(
            reference == _MATERIAL_ROOT or reference.startswith(f"{_MATERIAL_ROOT}.")
            for reference in claim.evidence_references
        )
        if claim.claim_type == "observation" and not cites_material:
            raise ContractValidationError(
                f"{label} is an observation but cites none of the supplied material"
            )
        if claim.claim_type == "inference" and not claim.alternative_explanations:
            raise ContractValidationError(
                f"{label} is an inference and must say how else it could be"
            )


def validate_assessment(
    config: ResearchPackConfig,
    document: dict[str, Any],
    brief: ResearchBrief,
) -> None:
    _validate_findings(document, brief)
    if brief.category not in config.allowed_stances:
        raise ContractValidationError(f"stance {brief.category.value!r} is not registered")
    allowed = {AnswerStance(value) for value in document["allowed_recommendations"]}
    if brief.category not in allowed:
        raise ContractValidationError(
            f"stance {brief.category.value!r} is not allowed by the request"
        )
    if not brief.material:
        raise ContractValidationError("research briefs are always material")
    limit = answer_word_limit(config, document)
    if _word_count(brief.summary) > limit:
        raise ContractValidationError(f"the answer exceeds {limit} words")
    if brief.category == AnswerStance.ANSWERED and brief.evidence_quality == "insufficient":
        raise ContractValidationError("an answered stance cannot rest on insufficient evidence")
    if brief.category == AnswerStance.CANNOT_ANSWER and not brief.missing_evidence:
        raise ContractValidationError("cannot_answer must name the missing evidence")
    if brief.category != AnswerStance.ANSWERED and not brief.open_questions:
        raise ContractValidationError(
            f"a {brief.category.value} brief must name its open questions"
        )


def validate_judgment(
    config: ResearchPackConfig,
    document: dict[str, Any],
    judgment: ResearchJudgment,
    *,
    available_claim_ids: frozenset[str],
) -> None:
    classified = (
        *judgment.supporting_claim_ids,
        *judgment.rejected_claim_ids,
        *judgment.unresolved_claim_ids,
    )
    if not classified:
        raise ContractValidationError("a research judgment must classify the submitted findings")
    unknown = set(classified) - available_claim_ids
    if unknown:
        raise ContractValidationError(f"judge classified unknown claim IDs: {sorted(unknown)!r}")
    omitted = available_claim_ids - set(classified)
    if omitted:
        raise ContractValidationError(f"judge omitted claim IDs: {sorted(omitted)!r}")
    if judgment.resolution_assessment is not None:
        validate_assessment(config, document, judgment.resolution_assessment)
    if judgment.verdict in {"insufficient_evidence", "escalate"}:
        brief = judgment.resolution_assessment
        if brief is None:
            raise ContractValidationError(f"{judgment.verdict} requires a resolution brief")
        if brief.category not in _SAFE_FALLBACK_STANCES:
            raise ContractValidationError(f"{judgment.verdict} requires a cautious fallback stance")


def validate_cross_review(
    config: ResearchPackConfig,
    document: dict[str, Any],
    response: ResearchCrossReviewResponse,
    *,
    peer_claim_ids: frozenset[str],
) -> None:
    reviewed = {review.claim_id for review in response.peer_claim_reviews}
    unknown = reviewed - peer_claim_ids
    if unknown:
        raise ContractValidationError(
            f"cross review classified unknown peer claim IDs: {sorted(unknown)!r}"
        )
    omitted = peer_claim_ids - reviewed
    if omitted:
        raise ContractValidationError(f"cross review omitted peer claim IDs: {sorted(omitted)!r}")
    for review in response.peer_claim_reviews:
        validate_evidence_references(
            document,
            review.evidence_references,
            label=f"peer claim {review.claim_id!r}",
            allowed_roots=EVIDENCE_REFERENCE_ROOTS,
        )
    validate_assessment(config, document, response.assessment)
