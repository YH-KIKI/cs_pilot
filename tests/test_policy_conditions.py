"""Replay stored omissions with fixed tools/models; no provider calls."""

import json
from copy import deepcopy
from datetime import datetime

import pytest

from app.agent import conditions
from app.agent.conditions import (
    policy_quote_requirements,
    project_reviewed_policy,
    review_policy_conditions,
)
from app.agent.evaluation import check_case
from app.agent.model import model_context
from app.config import ROOT
from app.consultation_contract import AppliedPolicy, ConsultationRequest, ConsultationResponse
from scripts.replay_policy_conditions import build_report, replay_engine

REFERENCE = datetime.fromisoformat("2026-10-22T12:00:00+09:00")


def recorded_p01():
    report = json.loads((ROOT / "docs/agent-evaluation-v9-2026-10-31.json").read_text("utf-8"))
    return next(row for row in report["cases"] if row["case_id"] == "P01")


def replay(proposals):
    return replay_engine(recorded_p01(), proposals)


def run_replay(engine):
    return engine.run(
        ConsultationRequest(question=recorded_p01()["question"]), reference_time=REFERENCE
    )


def test_recorded_omission_is_completed_from_verified_source_without_more_decisions():
    record = recorded_p01()
    search, finish = [row["proposal"] for row in record["decisions"]]
    engine, states = replay([search, finish, finish, finish])
    result = run_replay(engine)
    assert result.status == "answered"
    assert "배송 주소에 따라" in result.draft_reply
    assert len(states) == 2
    assert [event.tool_name for event in result.tool_events] == ["search_policy"]
    assert result.sources == ConsultationResponse.model_validate(record["response"]).sources


def test_recorded_omission_uses_existing_source_without_model_reconsideration():
    record = recorded_p01()
    search, finish = [row["proposal"] for row in record["decisions"]]
    source = next(
        s for s in record["response"]["sources"] if s["rule_group_id"] == "shipping-options"
    )
    quote = source["excerpt"].splitlines()[0]
    repaired = {
        **finish,
        "applied_policies": [{"text": quote, "evidence_ids": [source["evidence_id"]]}],
        "draft_reply": quote,
    }
    engine, states = replay([search, finish, repaired])
    result = run_replay(engine)
    assert len(states) == 2
    assert not states[-1]["feedback"]
    assert result.status == "answered"
    assert result.draft_reply == quote
    assert len(result.tool_events) == 1
    assert "제품은 재고가 확보되는 대로" not in result.draft_reply
    assert "파손" not in result.draft_reply


def test_model_context_carries_reviewed_condition_quote_before_answering():
    record = recorded_p01()
    search, finish = [row["proposal"] for row in record["decisions"]]
    engine, states = replay([search, finish, finish, finish])
    run_replay(engine)
    context = model_context(states[1])
    requirements = context["policy_quote_requirements"]
    assert len(requirements) == 1
    assert requirements[0]["verified"] is True
    assert "배송 주소에 따라" in requirements[0]["quote"]
    assert "결제 단계에 표시" in requirements[0]["quote"]
    assert "주문을 하고 나면" not in requirements[0]["quote"]


def complete_response():
    response = ConsultationResponse.model_validate(recorded_p01()["response"])
    requirement = policy_quote_requirements(response.sources)[0]
    quote = requirement["quote"]
    response.applied_policies = [
        AppliedPolicy(text=quote, evidence_ids=[requirement["evidence_id"]])
    ]
    response.draft_reply = quote
    return project_reviewed_policy(response).response


def test_archived_structural_pass_is_separate_from_condition_failure():
    response = ConsultationResponse.model_validate(recorded_p01()["response"])
    suite = json.loads((ROOT / "data/eval/cases.json").read_text("utf-8"))
    case = next(c for c in suite["cases"] if c["id"] == "P01")
    before = response.model_dump_json()
    result = check_case(case, response, REFERENCE)
    assert result["structural_pass"] is True
    assert result["policy_condition_review"]["status"] == "review_required"
    assert result["policy_condition_review"]["issues"][0]["unverified_fields"] == [
        "applied_policies",
        "recommendation",
        "draft_reply",
    ]
    assert result["semantic_checklist"]["review_status"] == "pending_manual_review"
    assert response.model_dump_json() == before


@pytest.mark.parametrize("field", ["applied_policies", "draft_reply"])
def test_each_customer_facing_field_is_checked_separately(field):
    response = complete_response()
    if field == "applied_policies":
        response.applied_policies[0].text = "표준 배송은 무료입니다."
    else:
        response.draft_reply = "표준 배송은 무료입니다."
    review = review_policy_conditions(response)
    assert review["status"] == "review_required"
    assert review["issues"][0]["unverified_fields"] == [field]


def test_noncanonical_whitespace_is_projected_without_claiming_semantic_grading():
    response = complete_response()
    response.draft_reply = "안녕하세요.\n" + response.draft_reply.replace(" ", "\n ")
    projected = project_reviewed_policy(response).response
    review = review_policy_conditions(projected)
    assert review["status"] == "preserved"
    assert review["semantic_accuracy_assessed"] is False


@pytest.mark.parametrize(
    "text",
    [
        "표준 배송 무료. 제품 배송 주소 옵션 시간 결제 단계 표시.",
        "표준 배송은 무료이며, 선택 가능한 배송 방식과 시간은 제품과 주소별로 결제 시 확인합니다.",
        "표준 배송은 무료가 아닙니다. 모든 배송 옵션과 시간은 무조건 동일합니다.",
    ],
)
def test_keywords_paraphrases_and_opposite_claims_do_not_prove_preservation(text):
    response = complete_response()
    response.draft_reply = text
    assert review_policy_conditions(response)["status"] == "review_required"


def test_surrounding_free_text_fails_server_output_integrity_audit():
    response = complete_response()
    response.draft_reply += " 모든 빠른 배송은 조건 없이 무료입니다."
    review = review_policy_conditions(response)
    assert review["status"] == "review_required"
    assert review["semantic_accuracy_assessed"] is False


def test_quote_under_another_citation_does_not_satisfy_applied_text():
    response = complete_response()
    quote = response.draft_reply
    response.applied_policies[0].text = "표준 배송 무료"
    other = next(s for s in response.sources if s.rule_group_id != "shipping-options")
    response.applied_policies.append(AppliedPolicy(text=quote, evidence_ids=[other.evidence_id]))
    assert review_policy_conditions(response)["issues"][0]["code"] == "unsupported_scope"


def test_unapplied_search_candidates_do_not_force_irrelevant_policy_listing():
    response = complete_response()
    other = next(s for s in response.sources if s.rule_group_id == "order-tracking")
    response.applied_policies = [
        AppliedPolicy(text=other.excerpt, evidence_ids=[other.evidence_id])
    ]
    response.draft_reply = other.excerpt
    response.recommendation.text = other.excerpt
    response.recommendation.evidence_ids = [other.evidence_id]
    assert review_policy_conditions(response)["status"] == "not_applicable"


@pytest.mark.parametrize(
    "field,value",
    [
        ("chunk_id", "changed-chunk"),
        ("source_url", "https://example.com/changed"),
        ("excerpt", "다른 본문"),
        ("title", "다른 제목"),
        ("collected_at", "2026-12-19T00:00:00Z"),
    ],
)
def test_unverified_source_never_supplies_a_repair_quote(field, value):
    response = complete_response()
    data = response.model_dump(mode="json")
    source = next(s for s in data["sources"] if s["rule_group_id"] == "shipping-options")
    source[field] = value
    response = ConsultationResponse.model_validate(data)
    assert policy_quote_requirements(response.sources)[0]["quote"] is None
    review = review_policy_conditions(response)
    assert review["status"] == "review_required"
    assert review["issues"][0]["code"] == "source_mismatch"


@pytest.mark.parametrize("change", ["missing", "invalid", "duplicate", "hash", "negative", "range"])
def test_invalid_rule_metadata_fails_closed(tmp_path, monkeypatch, change):
    data = json.loads(conditions.RULES_PATH.read_text("utf-8"))
    path = tmp_path / "rules.json"
    if change == "duplicate":
        data["rules"].append(deepcopy(data["rules"][0]))
    elif change == "hash":
        data["rules"][0]["text_sha256"] = "0" * 64
    elif change in {"negative", "range"}:
        data["rules"][0]["paragraph_index"] = -1 if change == "negative" else 100
    response = complete_response()
    if change != "missing":
        path.write_text("{" if change == "invalid" else json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(conditions, "RULES_PATH", path)
    assert review_policy_conditions(response)["status"] == "rules_unavailable"
    search, finish = [row["proposal"] for row in recorded_p01()["decisions"]]
    engine, states = replay([search, finish])
    result = run_replay(engine)
    assert result.status == "system_error"
    assert result.draft_reply is None
    assert len(states) == 2


def test_rule_consumer_is_data_driven_for_other_paragraphs(tmp_path, monkeypatch):
    data = json.loads(conditions.RULES_PATH.read_text("utf-8"))
    data["rules"][0]["requirement_id"] = "reviewed-second-paragraph"
    data["rules"][0]["paragraph_index"] = 1
    response = complete_response()
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(conditions, "RULES_PATH", path)
    quote = policy_quote_requirements(response.sources)[0]["quote"]
    assert quote.startswith("주문을 하고 나면")
    assert review_policy_conditions(response)["status"] == "review_required"
    response.applied_policies[0].text = quote
    response.draft_reply = quote
    projected = project_reviewed_policy(response).response
    assert review_policy_conditions(projected)["status"] == "preserved"
    assert projected.draft_reply == quote


def test_no_question_id_matching_or_extra_model_call_is_needed():
    record = recorded_p01()
    search, finish = [row["proposal"] for row in record["decisions"]]
    complete = complete_response()
    repaired = {
        **finish,
        "draft_reply": complete.draft_reply,
        "applied_policies": [p.model_dump() for p in complete.applied_policies],
    }
    engine, states = replay([search, finish, finish, repaired])
    result = engine.run(
        ConsultationRequest(question="표준 배송비와 다른 배송 방식의 확인 조건을 알려주세요."),
        reference_time=REFERENCE,
    )
    assert result.status == "answered"
    assert len(states) == 2
    assert len(result.tool_events) == 1


def test_non_answer_is_not_forced_into_an_answer():
    response = complete_response()
    response.status = "insufficient_evidence"
    response.draft_reply = None
    assert review_policy_conditions(response)["status"] == "not_applicable"


def test_offline_report_rechecks_archived_outputs_without_real_model_calls():
    report = build_report()
    assert len(report["archived_outputs_rechecked"]) == 24
    assert report["archived_structural_pass"] == 24
    assert "P01" in report["archived_quote_review_required"]
    assert report["paid_model_calls"] == report["embedding_calls"] == 0
    assert report["scenarios"]["stored_omission_repeated"]["response"]["draft_reply"]
    repaired = report["scenarios"]["scripted_source_quote_repair"]
    assert repaired["evaluation"]["structural_pass"] is True
    assert repaired["evaluation"]["policy_condition_review"]["status"] == "preserved"
