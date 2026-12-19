"""Behavioral regression: real paraphrases and contradictory proposals at the graph boundary."""

import json
from copy import deepcopy
from datetime import datetime

import pytest

from app.agent.conditions import (
    policy_quote_requirements,
    project_reviewed_policy,
    review_policy_conditions,
)
from app.config import ROOT
from app.consultation_contract import (
    AppliedPolicy,
    ConsultationRequest,
    ConsultationResponse,
    MissingField,
)
from app.repositories.orders import fetch_order
from scripts.replay_policy_conditions import replay_engine

REFERENCE = datetime.fromisoformat("2026-10-22T12:00:00+09:00")


def archived():
    data = json.loads((ROOT / "docs/agent-evaluation-v9-2026-10-31.json").read_text("utf-8"))
    return next(row for row in data["cases"] if row["case_id"] == "P01")


def run(record, proposals):
    engine, states = replay_engine(record, proposals)
    result = engine.run(ConsultationRequest(question=record["question"]), reference_time=REFERENCE)
    return result, states


@pytest.mark.parametrize("number", [1, 2, 3])
def test_real_correct_paraphrase_needs_no_additional_decision(number):
    path = ROOT / f"docs/p01-v10-3runs-key-renewed/run-{number}.json"
    row = json.loads(path.read_text("utf-8"))
    record = {"question": archived()["question"], "response": row["response"]}
    result, states = run(record, [step["proposal"] for step in row["decisions"]])
    assert result.status == "answered"
    assert len(states) == 2
    assert len(result.tool_events) == 1


def test_contradictory_free_text_cannot_survive_in_any_answer_field():
    record = archived()
    search, finish = [step["proposal"] for step in record["decisions"]]
    source = ConsultationResponse.model_validate(record["response"])
    requirement = policy_quote_requirements(source.sources)[0]
    quote = requirement["quote"]
    bad = " 모든 빠른 배송은 조건 없이 무료입니다."
    proposal = deepcopy(finish)
    proposal["draft_reply"] = quote + bad
    proposal["applied_policies"][0]["text"] = quote + bad
    proposal["recommendation"]["text"] = bad
    result, states = run(record, [search, proposal])
    assert result.status == "answered"
    assert len(states) == 2
    for text in [
        result.draft_reply,
        result.recommendation.text,
        *[policy.text for policy in result.applied_policies],
    ]:
        assert bad.strip() not in text
        assert quote in text


def test_projection_is_idempotent_and_does_not_mutate_the_proposal():
    response = ConsultationResponse.model_validate(archived()["response"])
    before = response.model_dump_json()
    projected = project_reviewed_policy(response)
    again = project_reviewed_policy(projected.response)
    assert response.model_dump_json() == before
    assert projected.response == again.response
    assert review_policy_conditions(projected.response)["status"] == "preserved"


@pytest.mark.parametrize("field", ["draft_reply", "recommendation", "applied_policies"])
def test_tampering_after_projection_is_detected_for_every_answer_surface(field):
    response = project_reviewed_policy(
        ConsultationResponse.model_validate(archived()["response"])
    ).response
    if field == "draft_reply":
        response.draft_reply += " 모든 빠른 배송은 조건 없이 무료입니다."
    elif field == "recommendation":
        response.recommendation.text = "표준 배송은 유료입니다."
    else:
        response.applied_policies[0].text = "표준 배송 무료"
    review = review_policy_conditions(response)
    assert review["status"] == "review_required"
    assert review["issues"][0]["unverified_fields"] == [field]


@pytest.mark.parametrize("scope", ["mixed", "order", "questions", "extra_recommendation"])
def test_unsupported_scopes_withhold_all_generated_claims_but_keep_facts(scope):
    response = ConsultationResponse.model_validate(archived()["response"])
    other = next(s for s in response.sources if s.rule_group_id == "order-tracking")
    if scope == "mixed":
        response.applied_policies.append(
            AppliedPolicy(text=other.excerpt, evidence_ids=[other.evidence_id])
        )
    elif scope == "order":
        response.order_result = fetch_order("A01", ROOT / "data/runtime/orders.sqlite3")
    elif scope == "questions":
        response.missing_fields = [
            MissingField(field="other", item_id=None, question="추가 확인 필요")
        ]
    else:
        response.recommendation.evidence_ids.append(other.evidence_id)
    projection = project_reviewed_policy(response)
    result = projection.response
    assert projection.reason == "unsupported_scope"
    assert result.status == "insufficient_evidence"
    assert result.draft_reply is None and not result.applied_policies
    assert result.order_result == response.order_result
    assert result.sources == response.sources
    assert result.tool_events == response.tool_events


def test_contract_errors_are_rejected_before_any_text_is_projected():
    record = archived()
    search, finish = [row["proposal"] for row in record["decisions"]]
    finish = deepcopy(finish)
    finish["recommendation"]["evidence_ids"] = ["invented-source"]
    result, states = run(record, [search, finish])
    assert result.status == "system_error"
    assert result.draft_reply is None
    assert len(states) == 2


def test_last_allowed_decision_can_use_verified_source_without_a_fifth_call():
    record = archived()
    search, finish = [row["proposal"] for row in record["decisions"]]
    result, states = run(record, [finish, finish, search, finish])
    assert result.status == "answered"
    assert len(states) == 4 and len(result.tool_events) == 1
    assert "결제 단계에 표시" in result.draft_reply


def test_repeated_premature_answers_still_stop_at_four_decisions():
    record = archived()
    finish = record["decisions"][-1]["proposal"]
    result, states = run(record, [finish] * 5)
    assert len(states) == 4
    assert result.status == "insufficient_evidence"
    assert result.draft_reply is None
    assert result.tool_events == []


def test_recommendation_citation_alone_also_triggers_output_ownership():
    response = ConsultationResponse.model_validate(archived()["response"])
    response.applied_policies[0].evidence_ids = []
    response.recommendation.text = "모든 빠른 배송은 조건 없이 무료입니다."
    projection = project_reviewed_policy(response)
    assert projection.reason == "source_projection"
    assert "모든 빠른 배송은 조건 없이 무료입니다." not in projection.response.recommendation.text


def test_reviewed_citation_in_recommendation_cannot_bypass_mixed_scope_guard():
    response = ConsultationResponse.model_validate(archived()["response"])
    other = next(s for s in response.sources if s.rule_group_id == "order-tracking")
    response.applied_policies = [
        AppliedPolicy(text=other.excerpt, evidence_ids=[other.evidence_id])
    ]
    response.recommendation.text = "모든 빠른 배송은 조건 없이 무료입니다."
    projection = project_reviewed_policy(response)
    assert projection.reason == "unsupported_scope"
    assert projection.response.status == "insufficient_evidence"
