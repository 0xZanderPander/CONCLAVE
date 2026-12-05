import json
from datetime import datetime

import pytest

from conclave.domain.enums import ReviewerSlot, ReviewStage
from conclave.paths import design_fixtures_root
from conclave.plans.models import ProviderPolicy, ReviewPlan, ReviewPlanRevision
from conclave.plans.scheduling import effective_revision, is_due, next_due, slots_due


def _load_plan() -> ReviewPlan:
    with (design_fixtures_root() / "review-plan-revision.json").open(encoding="utf-8") as source:
        fixture = json.load(source)

    revisions = []
    for item in fixture["revisions"]:
        revisions.append(
            ReviewPlanRevision.model_validate(
                {
                    "plan_id": fixture["plan_id"],
                    "deployment_id": fixture["deployment_id"],
                    **item,
                }
            )
        )
    return ReviewPlan(
        plan_id=fixture["plan_id"],
        deployment_id=fixture["deployment_id"],
        revisions=tuple(revisions),
    )


def test_future_revision_does_not_change_earlier_sessions() -> None:
    plan = _load_plan()

    before_change = effective_revision(plan, datetime.fromisoformat("2026-07-17T23:59:00+00:00"))
    after_change = effective_revision(plan, datetime.fromisoformat("2026-07-18T00:00:00+00:00"))

    assert before_change.revision == 3
    assert after_change.revision == 4


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-07-19T08:00:00+00:00", {ReviewerSlot.A, ReviewerSlot.B}),
        ("2026-07-24T08:00:00+00:00", {ReviewerSlot.A}),
        ("2026-07-24T16:00:00+00:00", {ReviewerSlot.A, ReviewerSlot.B}),
    ],
)
def test_independent_a_b_cadences(at: str, expected: set[ReviewerSlot]) -> None:
    revision = _load_plan().revisions[-1]
    assert slots_due(revision, datetime.fromisoformat(at)) == expected


def test_event_only_c_is_never_due() -> None:
    revision = _load_plan().revisions[-1]
    c_schedule = revision.slots[ReviewerSlot.C]

    assert not is_due(c_schedule, datetime.fromisoformat("2026-07-24T16:00:00+00:00"))
    assert next_due(c_schedule, datetime.fromisoformat("2026-07-24T16:00:00+00:00")) is None


def test_triggered_b_does_not_move_next_scheduled_audit() -> None:
    revision = _load_plan().revisions[-1]
    b_schedule = revision.slots[ReviewerSlot.B]
    off_cadence_trigger = datetime.fromisoformat("2026-07-24T12:00:00+00:00")

    assert next_due(b_schedule, off_cadence_trigger) == datetime.fromisoformat(
        "2026-07-24T16:00:00+00:00"
    )


def test_provider_limits_can_be_tuned_by_review_stage() -> None:
    schedule = _load_plan().revisions[-1].slots[ReviewerSlot.C].model_copy(
        update={
            "judging_provider_policy": ProviderPolicy(
                max_input_characters=60_000,
                max_cost_usd=0.25,
            )
        }
    )

    assert (
        schedule.provider_policy_for_stage(ReviewStage.INDEPENDENT)
        == schedule.provider_policy
    )
    assert (
        schedule.provider_policy_for_stage(ReviewStage.JUDGING).max_input_characters
        == 60_000
    )


# Content hashes of plan revisions seeded before ``max_lifetime_attempts`` existed. A reseed
# refuses a changed hash, so adding a policy field must not change them.
_SEEDED_PLAN_HASHES = {
    ("rp_meta_giveaway", 3): (
        "sha256:ca1a5a164d7fa25255eb1b4aedce983727a266d0130752daffd9127523292a15"
    ),
    ("rp_meta_giveaway", 4): (
        "sha256:e35b45b3d3632cd691841f820253b6b6d94ba99e7abe2813283b8f10471581fc"
    ),
    ("rp_vorago_venture", 1): (
        "sha256:7476318f451094400c4f2b68eaa4f4a504ac7bbe61fa3cbd8e4ae482a423bddf"
    ),
    ("rp_vorago_venture", 2): (
        "sha256:77df6a78489f9a3779dd95b2b4a4ca7c873f640d0aa47ec57b71087d2185a212"
    ),
    ("rp_vorago_venture", 3): (
        "sha256:7945df817f63e139fcfdff861175c3409d874e19e4d6f02d042e340fab21ad32"
    ),
    ("rp_vorago_research", 1): (
        "sha256:90c4d03f98d6bf42b4d4411d7d2b0f9577f9e7abe057b456b131e67e350116de"
    ),
    ("rp_vorago_venture", 4): (
        "sha256:0e6d070faf328cfee130f62bebb3ca599fdd795c34de1dd8346b3cb0dc78779b"
    ),
}


def test_an_unset_lifetime_limit_leaves_seeded_plan_hashes_unchanged() -> None:
    from conclave.fixtures import load_all_plan_revisions
    from conclave.ledger.repository import canonical_hash
    from conclave.plans.models import ProviderPolicy

    assert "max_lifetime_attempts" not in ProviderPolicy().model_dump(mode="json")
    capped = ProviderPolicy(max_lifetime_attempts=2).model_dump(mode="json")
    assert capped["max_lifetime_attempts"] == 2
    hashes = {
        (revision.plan_id, revision.revision): canonical_hash(revision.model_dump(mode="json"))
        for revision in load_all_plan_revisions()
    }
    for key, expected in _SEEDED_PLAN_HASHES.items():
        assert hashes[key] == expected, key


def test_the_research_plan_caps_every_call_at_two_attempts_for_life() -> None:
    from conclave.domain.enums import ReviewStage
    from conclave.fixtures import load_sphinx_plan_revisions

    revisions = load_sphinx_plan_revisions()
    assert [revision.revision for revision in revisions] == [1, 2]
    for revision in revisions:
        for schedule in revision.slots.values():
            for stage in ReviewStage:
                assert schedule.provider_policy_for_stage(stage).max_lifetime_attempts == 2


def test_research_plan_revision_2_is_revision_1_with_the_p2_prompts() -> None:
    from conclave.fixtures import load_sphinx_plan_revisions

    first, second = load_sphinx_plan_revisions()
    one = first.model_dump(mode="json")
    two = second.model_dump(mode="json")
    for name, slot in one["slots"].items():
        for key, value in list(slot.items()):
            if key.endswith("prompt_version") and value is not None:
                slot[key] = value.replace("-p1", "-p2")
        slot["anchor_at"] = two["slots"][name]["anchor_at"]
    one["revision"], one["effective_at"] = two["revision"], two["effective_at"]
    assert one == two          # same models, prices, limits and lifetime caps
