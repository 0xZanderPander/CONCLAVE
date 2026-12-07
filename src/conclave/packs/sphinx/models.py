"""Sphinx (research brief) reviewer output models.

Shape follows the engine's three-output protocol -- assessment, cross-review response,
judgment -- with research-brief content: a stance on the question, the direct answer, findings
as structured claims, the assumptions underneath them, risks, open questions and next research
steps.

A claim of type ``observation`` restates the supplied material; ``inference`` and
``uncertainty`` claims carry the models' own knowledge and must say how else it could be.
"""

from typing import Any, Literal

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


# ---------------------------------------------------------------- what a provider is asked for
#
# A provider writes its findings in three lists, one per kind, rather than one list with a type
# field: each kind's own requirements are then part of the structured-output schema the provider
# is held to (an inference cannot be written without an alternative explanation), instead of a
# rule Conclave can only check after the call. Conclave turns the lists back into the brief's
# typed claims, in this order, before anything else sees them.


class ResearchObservation(BaseModel):
    """What the supplied material says, citing it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1)
    evidence_references: tuple[str, ...] = Field(min_length=1)


class ResearchInference(BaseModel):
    """What the model brings from its own knowledge, with how else it could be."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1)
    evidence_references: tuple[str, ...] = Field(min_length=1)
    alternative_explanations: tuple[str, ...] = Field(min_length=1)


class ResearchUncertainty(BaseModel):
    """What the model does not know, or knows may be out of date."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1)
    evidence_references: tuple[str, ...] = Field(min_length=1)
    alternative_explanations: tuple[str, ...] = ()


def _cites_material(item: "ResearchObservation") -> bool:
    return any(
        reference == "sections.evidence" or reference.startswith("sections.evidence.")
        for reference in item.evidence_references
    )


class ResearchBriefProviderOutput(BaseModel):
    """Provider-authored brief: findings by kind, before Conclave assigns claim IDs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: AnswerStance
    summary: str = Field(min_length=1)
    observations: tuple[ResearchObservation, ...] = ()
    inferences: tuple[ResearchInference, ...] = ()
    uncertainties: tuple[ResearchUncertainty, ...] = ()
    assumptions: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()
    risk: Literal["low", "medium", "high"] = "medium"
    confidence: float = Field(ge=0, le=1)
    evidence_quality: Literal["strong", "adequate", "weak", "insufficient"]
    missing_evidence: tuple[str, ...] = ()

    def to_brief(self) -> ResearchBrief:
        # An "observation" that cites none of the supplied material is not one: it is kept as an
        # uncertainty -- model knowledge, unverified -- instead of refusing the whole brief. A
        # finding's label only ever becomes more cautious here, never less.
        observations = [item for item in self.observations if _cites_material(item)]
        downgraded = [item for item in self.observations if not _cites_material(item)]
        claims = (
            *(
                AssessmentClaim(
                    claim_type="observation",
                    statement=item.statement,
                    evidence_references=item.evidence_references,
                )
                for item in observations
            ),
            *(
                AssessmentClaim(
                    claim_type="inference",
                    statement=item.statement,
                    evidence_references=item.evidence_references,
                    alternative_explanations=item.alternative_explanations,
                )
                for item in self.inferences
            ),
            *(
                AssessmentClaim(
                    claim_type="uncertainty",
                    statement=item.statement,
                    evidence_references=item.evidence_references,
                    alternative_explanations=getattr(item, "alternative_explanations", ()),
                )
                for item in (*downgraded, *self.uncertainties)
            ),
        )
        fields = self.model_dump(exclude={"observations", "inferences", "uncertainties"})
        return ResearchBrief(**fields, claims=claims)


class ResearchCrossReviewProviderOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disposition: Literal["affirm", "revise"]
    peer_claim_reviews: tuple[PeerClaimReview, ...] = Field(min_length=1)
    assessment: ResearchBriefProviderOutput


class ResearchJudgmentProviderOutput(ResearchJudgment):
    resolution_assessment: ResearchBriefProviderOutput | None = None  # type: ignore[assignment]


_FINDING_LISTS = frozenset({"observations", "inferences", "uncertainties"})


def _brief_payload(payload: Any) -> Any:
    """A provider-shaped brief as the stored brief's payload; anything else unchanged."""

    if isinstance(payload, dict) and _FINDING_LISTS & payload.keys():
        brief = ResearchBriefProviderOutput.model_validate(payload).to_brief()
        return brief.model_dump(mode="json")
    return payload


def internal_payload(kind: str, payload: Any) -> Any:
    """Turn a provider's output into the pack's stored shape. Stored payloads (a brief with
    ``claims``) and model instances pass through untouched."""

    if not isinstance(payload, dict):
        return payload
    if kind == "assessment":
        return _brief_payload(payload)
    if kind == "cross_review" and "assessment" in payload:
        return {**payload, "assessment": _brief_payload(payload["assessment"])}
    if kind == "judgment" and isinstance(payload.get("resolution_assessment"), dict):
        return {
            **payload,
            "resolution_assessment": _brief_payload(payload["resolution_assessment"]),
        }
    return payload
