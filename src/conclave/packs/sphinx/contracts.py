"""Sphinx's approved (seat, stage, schema) -> provider contract table."""

from conclave.domain.enums import ReviewerSlot, ReviewStage
from conclave.packs.base import ProviderContract
from conclave.packs.sphinx.models import (
    ResearchBriefProviderOutput,
    ResearchCrossReviewProviderOutput,
    ResearchJudgmentProviderOutput,
)
from conclave.packs.sphinx.prompts import (
    AUDITOR_B_CROSS_INSTRUCTIONS,
    AUDITOR_B_CROSS_PROMPT_VERSION,
    AUDITOR_B_CROSS_ROLE_VERSION,
    AUDITOR_B_INSTRUCTIONS,
    AUDITOR_B_PROMPT_VERSION,
    AUDITOR_B_ROLE_VERSION,
    JUDGE_C_BLIND_INSTRUCTIONS,
    JUDGE_C_BLIND_PROMPT_VERSION,
    JUDGE_C_BLIND_ROLE_VERSION,
    JUDGE_C_JUDGE_INSTRUCTIONS,
    JUDGE_C_JUDGE_PROMPT_VERSION,
    JUDGE_C_JUDGE_ROLE_VERSION,
    RESEARCHER_A_CROSS_INSTRUCTIONS,
    RESEARCHER_A_CROSS_PROMPT_VERSION,
    RESEARCHER_A_CROSS_ROLE_VERSION,
    RESEARCHER_A_INSTRUCTIONS,
    RESEARCHER_A_PROMPT_VERSION,
    RESEARCHER_A_ROLE_VERSION,
)

ASSESSMENT_SCHEMA = "research-brief-v1"
CROSS_REVIEW_SCHEMA = "research-cross-review-v1"
JUDGMENT_SCHEMA = "research-judgment-v1"

CONTRACTS: dict[tuple[ReviewerSlot, ReviewStage, str], ProviderContract] = {
    (ReviewerSlot.A, ReviewStage.INDEPENDENT, ASSESSMENT_SCHEMA): ProviderContract(
        RESEARCHER_A_ROLE_VERSION,
        RESEARCHER_A_PROMPT_VERSION,
        ASSESSMENT_SCHEMA,
        RESEARCHER_A_INSTRUCTIONS,
        ResearchBriefProviderOutput,
        "conclave_research_brief_v1",
    ),
    (ReviewerSlot.B, ReviewStage.INDEPENDENT, ASSESSMENT_SCHEMA): ProviderContract(
        AUDITOR_B_ROLE_VERSION,
        AUDITOR_B_PROMPT_VERSION,
        ASSESSMENT_SCHEMA,
        AUDITOR_B_INSTRUCTIONS,
        ResearchBriefProviderOutput,
        "conclave_research_brief_v1",
    ),
    (ReviewerSlot.A, ReviewStage.CROSS_REVIEW, CROSS_REVIEW_SCHEMA): ProviderContract(
        RESEARCHER_A_CROSS_ROLE_VERSION,
        RESEARCHER_A_CROSS_PROMPT_VERSION,
        CROSS_REVIEW_SCHEMA,
        RESEARCHER_A_CROSS_INSTRUCTIONS,
        ResearchCrossReviewProviderOutput,
        "conclave_research_cross_review_v1",
    ),
    (ReviewerSlot.B, ReviewStage.CROSS_REVIEW, CROSS_REVIEW_SCHEMA): ProviderContract(
        AUDITOR_B_CROSS_ROLE_VERSION,
        AUDITOR_B_CROSS_PROMPT_VERSION,
        CROSS_REVIEW_SCHEMA,
        AUDITOR_B_CROSS_INSTRUCTIONS,
        ResearchCrossReviewProviderOutput,
        "conclave_research_cross_review_v1",
    ),
    (ReviewerSlot.C, ReviewStage.INDEPENDENT, ASSESSMENT_SCHEMA): ProviderContract(
        JUDGE_C_BLIND_ROLE_VERSION,
        JUDGE_C_BLIND_PROMPT_VERSION,
        ASSESSMENT_SCHEMA,
        JUDGE_C_BLIND_INSTRUCTIONS,
        ResearchBriefProviderOutput,
        "conclave_research_brief_v1",
    ),
    (ReviewerSlot.C, ReviewStage.JUDGING, JUDGMENT_SCHEMA): ProviderContract(
        JUDGE_C_JUDGE_ROLE_VERSION,
        JUDGE_C_JUDGE_PROMPT_VERSION,
        JUDGMENT_SCHEMA,
        JUDGE_C_JUDGE_INSTRUCTIONS,
        ResearchJudgmentProviderOutput,
        "conclave_research_judgment_v1",
    ),
}
