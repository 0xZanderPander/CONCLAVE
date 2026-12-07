"""The sphinx pack: Conclave configured to write a research brief.

Three seats answer one question about a project from the supplied material and what their
models already know -- no browsing, no tools -- cross-review, and a judge always decides between
the answers (two briefs are never merged by the comparator); the caller receives one brief and
decides what to do with it. A pack never learns
who calls it.
"""

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator, FormatChecker
from pydantic import BaseModel

from conclave.contracts.errors import ContractValidationError
from conclave.domain.enums import ReviewerSlot, ReviewStage
from conclave.packs.base import (
    OutputKind,
    PackConfig,
    ProviderContract,
    RequestEligibility,
    ReviewPack,
)
from conclave.packs.comparison import ComparisonResult
from conclave.packs.sphinx import rules
from conclave.packs.sphinx.comparison import compare_research_briefs
from conclave.packs.sphinx.config import TASK_PACK_REF, ResearchPackConfig, default_config
from conclave.packs.sphinx.contracts import (
    ASSESSMENT_SCHEMA,
    CONTRACTS,
    CROSS_REVIEW_SCHEMA,
    JUDGMENT_SCHEMA,
)
from conclave.packs.sphinx.models import (
    ResearchBrief,
    ResearchCrossReviewResponse,
    ResearchJudgment,
    internal_payload,
)

CONTRACTS_ROOT = Path(__file__).resolve().parent / "contracts"


def contracts_root() -> Path:
    return CONTRACTS_ROOT


def load_request_fixture(name: str = "01-market-question.json") -> dict[str, Any]:
    path = CONTRACTS_ROOT / "fixtures" / "request" / Path(name).name
    with path.open(encoding="utf-8") as source:
        return json.load(source)


class SphinxPack(ReviewPack):
    pack_id = "sphinx"
    task_pack_ref = TASK_PACK_REF
    # Cheaper models slip on the brief's finer rules now and then; one corrected try per call,
    # within the plan's attempts, rather than losing the whole brief (F5b live run, Al 2026-12-06).
    retries_rejected_output = True

    def __init__(self, config: ResearchPackConfig | None = None) -> None:
        self._config = config or default_config()
        with self.result_schema_path.open(encoding="utf-8") as source:
            schema = json.load(source)
        Draft7Validator.check_schema(schema)
        self._result_validator = Draft7Validator(schema, format_checker=FormatChecker())

    # ------------------------------------------------------------------ identity
    @property
    def config(self) -> ResearchPackConfig:
        return self._config

    def config_from_document(self, document: dict[str, Any]) -> ResearchPackConfig:
        return ResearchPackConfig.model_validate(document)

    # --------------------------------------------------------------------- input
    @property
    def request_schema_path(self) -> Path:
        return CONTRACTS_ROOT / "schemas" / "research-question.v1.schema.json"

    def validate_request(self, document: dict[str, Any]) -> RequestEligibility:
        rules.validate_binding(self._config, document)
        return rules.evaluate_eligibility(self._config, document)

    # ------------------------------------------------------------------- outputs
    @property
    def assessment_type(self) -> type[ResearchBrief]:
        return ResearchBrief

    @property
    def cross_review_type(self) -> type[ResearchCrossReviewResponse]:
        return ResearchCrossReviewResponse

    @property
    def judgment_type(self) -> type[ResearchJudgment]:
        return ResearchJudgment

    def output_kind(self, stage: ReviewStage, schema_version: str) -> OutputKind:
        if stage == ReviewStage.JUDGING:
            return "judgment"
        if stage == ReviewStage.CROSS_REVIEW:
            return "cross_review"
        return "assessment"

    def parse_output(
        self,
        stage: ReviewStage,
        schema_version: str,
        payload: Any,
    ) -> BaseModel:
        # Providers write findings in one list per kind (models.ResearchBriefProviderOutput);
        # the stored brief keeps them as typed claims.
        kind = self.output_kind(stage, schema_version)
        return super().parse_output(stage, schema_version, internal_payload(kind, payload))

    def assigns_claim_ids(self, schema_version: str) -> bool:
        return schema_version in {ASSESSMENT_SCHEMA, CROSS_REVIEW_SCHEMA, JUDGMENT_SCHEMA}

    def judgment_consumes_cross_review_responses(self, schema_version: str) -> bool:
        return schema_version == JUDGMENT_SCHEMA

    def provider_contract(
        self,
        slot: ReviewerSlot,
        stage: ReviewStage,
        schema_version: str,
    ) -> ProviderContract:
        try:
            return CONTRACTS[(slot, stage, schema_version)]
        except KeyError as exc:
            raise LookupError(
                f"the sphinx contract for seat {slot.value} during {stage.value} "
                f"with schema {schema_version!r} is not approved"
            ) from exc

    # ------------------------------------------------ normalization + validation
    def normalize_assessment(
        self,
        document: dict[str, Any],
        assessment: BaseModel,
        *,
        config: PackConfig,
    ) -> ResearchBrief:
        assert isinstance(assessment, ResearchBrief)
        return rules.normalize_assessment(assessment)

    def normalize_judgment(
        self,
        document: dict[str, Any],
        judgment: BaseModel,
        *,
        config: PackConfig,
    ) -> ResearchJudgment:
        assert isinstance(judgment, ResearchJudgment)
        return rules.normalize_judgment(judgment)

    def validate_assessment(
        self,
        document: dict[str, Any],
        assessment: BaseModel,
        *,
        config: PackConfig,
        schema_version: str,
    ) -> None:
        assert isinstance(assessment, ResearchBrief)
        assert isinstance(config, ResearchPackConfig)
        rules.validate_assessment(config, document, assessment)

    def validate_judgment(
        self,
        document: dict[str, Any],
        judgment: BaseModel,
        *,
        config: PackConfig,
        schema_version: str,
        available_claim_ids: frozenset[str],
    ) -> None:
        assert isinstance(judgment, ResearchJudgment)
        assert isinstance(config, ResearchPackConfig)
        rules.validate_judgment(config, document, judgment, available_claim_ids=available_claim_ids)

    def validate_cross_review(
        self,
        document: dict[str, Any],
        response: BaseModel,
        *,
        peer_claim_ids: frozenset[str],
        config: PackConfig,
    ) -> None:
        assert isinstance(response, ResearchCrossReviewResponse)
        assert isinstance(config, ResearchPackConfig)
        rules.validate_cross_review(config, document, response, peer_claim_ids=peer_claim_ids)

    # ----------------------------------------------------------------- deciding
    def compare(
        self,
        left: BaseModel,
        right: BaseModel,
        *,
        config: PackConfig,
        failed_goal: bool = False,
    ) -> ComparisonResult:
        assert isinstance(left, ResearchBrief) and isinstance(right, ResearchBrief)
        assert isinstance(config, ResearchPackConfig)
        return compare_research_briefs(left, right, config)

    def recommendation_material(self, assessment: BaseModel, *, config: PackConfig) -> bool:
        return True

    def can_auto_resolve(self, final: BaseModel) -> bool:
        # The caller decides what to do with every brief; nothing resolves without it.
        return False

    # ------------------------------------------------------------------- result
    @property
    def result_contract_version(self) -> str:
        return "research-brief/v1"

    @property
    def result_schema_path(self) -> Path:
        return CONTRACTS_ROOT / "schemas" / "research-brief.v1.schema.json"

    def recommendation_document(self, final: BaseModel) -> dict[str, Any]:
        assert isinstance(final, ResearchBrief)
        return {
            "category": final.category.value,
            "summary": final.summary,
            "assumptions": list(final.assumptions),
            "risks": list(final.risks),
            "open_questions": list(final.open_questions),
            "next_steps": list(final.next_steps),
        }

    def result_extensions(self, final: BaseModel) -> dict[str, Any]:
        # Parallel to ``claims``: the shared public claim has no type, and a caller needs it to
        # tell a finding read in its own material from the panel's reasoning or model knowledge.
        assert isinstance(final, ResearchBrief)
        return {"claim_types": [claim.claim_type for claim in final.claims]}

    @property
    def result_extension_keys(self) -> tuple[str, ...]:
        return ("claim_types",)

    def validate_result(self, document: dict[str, Any], request: dict[str, Any]) -> None:
        errors = sorted(self._result_validator.iter_errors(document), key=lambda e: list(e.path))
        if errors:
            messages = []
            for error in errors:
                location = ".".join(str(part) for part in error.path) or "$"
                messages.append(f"{location}: {error.message}")
            raise ContractValidationError("\n".join(messages))
        if len(document["claim_types"]) != len(document["claims"]):
            raise ContractValidationError("research brief: claim_types must match claims")
        if document["request_idempotency_key"] != request["idempotency_key"]:
            raise ContractValidationError("research brief: idempotency correlation does not match")
        if document["occurrence_id"] != request["review_trigger"]["occurrence_id"]:
            raise ContractValidationError("research brief: occurrence correlation does not match")
        if document["recommendation"]["category"] not in request["allowed_recommendations"]:
            raise ContractValidationError("research brief: stance is not allowed")
        if document["status"] == "auto_resolved":
            raise ContractValidationError("research brief: a research brief cannot auto-resolve")
        if document["disagreement"]["level"] == "tie_broken":
            reviewers = document["panel_metadata"]["reviewers"]
            independent = [
                index
                for index, reviewer in enumerate(reviewers)
                if reviewer["slot"] == "C" and reviewer["stage"] == "independent"
            ]
            judging = [
                index
                for index, reviewer in enumerate(reviewers)
                if reviewer["slot"] == "C" and reviewer["stage"] == "judging"
            ]
            if not independent or not judging or min(independent) >= min(judging):
                raise ContractValidationError("research brief: invalid judge ordering")


def sphinx_pack() -> SphinxPack:
    return SphinxPack()
