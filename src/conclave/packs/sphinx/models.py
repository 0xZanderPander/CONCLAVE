"""Sphinx (research brief) reviewer output models.

Shape follows the engine's three-output protocol -- assessment, cross-review response,
judgment -- with research-brief content: a stance on the question, the direct answer, findings
as structured claims, the assumptions underneath them, risks, open questions and next research
steps.

A claim of type ``observation`` restates the supplied material; ``inference`` and
``uncertainty`` claims carry the models' own knowledge and must say how else it could be.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from conclave.packs.claims import AssessmentClaim, PeerClaimReview
from conclave.packs.sphinx.vocabulary import AnswerStance


class ResearchBrief(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: AnswerStance
    summary: str = Field(min_length=1)
    claims: tuple[str | AssessmentClaim, ...] = ()
    assumptions: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()
    material: bool = True
    risk: Literal["low", "medium", "high"] = "medium"
    confidence: float = Field(ge=0, le=1)
    evidence_quality: Literal["strong", "adequate", "weak", "insufficient"]
    missing_evidence: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_claim_ids(self) -> "ResearchBrief":
        claim_ids = [
            claim.claim_id
            for claim in self.claims
            if isinstance(claim, AssessmentClaim) and claim.claim_id is not None
        ]
        if len(claim_ids) != len(set(claim_ids)):
            raise ValueError("brief claim IDs must be unique")
        return self


class ResearchCrossReviewResponse(BaseModel):
    """One bounded cross-review response plus the reviewer's complete brief."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    disposition: Literal["affirm", "revise"]
    peer_claim_reviews: tuple[PeerClaimReview, ...] = Field(min_length=1)
    assessment: ResearchBrief

    @model_validator(mode="after")
    def validate_peer_claim_ids(self) -> "ResearchCrossReviewResponse":
        claim_ids = [review.claim_id for review in self.peer_claim_reviews]
        if len(claim_ids) != len(set(claim_ids)):
            raise ValueError("cross review cannot classify a peer claim more than once")
        return self


class ResearchJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: Literal[
        "select_a",
        "select_b",
        "synthesize",
        "insufficient_evidence",
        "escalate",
    ]
    summary: str = Field(min_length=1)
    selected_slot: Literal["A", "B"] | None = None
    resolution_assessment: ResearchBrief | None = None
    confidence: float = Field(ge=0, le=1)
    evidence_quality: Literal["strong", "adequate", "weak", "insufficient"]
    supporting_claim_ids: tuple[str, ...] = ()
    rejected_claim_ids: tuple[str, ...] = ()
    unresolved_claim_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_verdict(self) -> "ResearchJudgment":
        classified_ids = (
            *self.supporting_claim_ids,
            *self.rejected_claim_ids,
            *self.unresolved_claim_ids,
        )
        if len(classified_ids) != len(set(classified_ids)):
            raise ValueError("judge claim classifications must not overlap")
        if any(not claim_id.startswith("clm_") for claim_id in classified_ids):
            raise ValueError("judge claim classifications require claim IDs")
        expected_slot = {"select_a": "A", "select_b": "B"}.get(self.verdict)
        if expected_slot is not None:
            if self.selected_slot != expected_slot:
                raise ValueError(f"{self.verdict} requires selected_slot={expected_slot}")
            if self.resolution_assessment is not None:
                raise ValueError("select verdicts cannot include a resolution brief")
            return self
        if self.selected_slot is not None:
            raise ValueError(f"{self.verdict} cannot select a reviewer slot")
        if self.resolution_assessment is None:
            raise ValueError(f"{self.verdict} requires a resolution brief")
        return self

    # The engine reads this legacy field on every judgment type.
    @property
    def unresolved_claims(self) -> tuple[str, ...]:
        return ()


class ResearchBriefProviderOutput(ResearchBrief):
    """Provider-authored brief before Conclave assigns claim IDs."""

    claims: tuple[AssessmentClaim, ...] = Field(min_length=1)


class ResearchCrossReviewProviderOutput(ResearchCrossReviewResponse):
    assessment: ResearchBriefProviderOutput


class ResearchJudgmentProviderOutput(ResearchJudgment):
    resolution_assessment: ResearchBriefProviderOutput | None = None
