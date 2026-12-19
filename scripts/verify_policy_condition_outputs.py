"""Verify the unchanged guard with archived/synthetic proposals; no paid API calls."""

import argparse
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from app.agent import conditions
from app.agent.conditions import policy_quote_requirements, review_policy_conditions
from app.agent.evaluation import check_case
from app.agent.graph import ConsultationEngine
from app.agent.models import NextAction
from app.config import ROOT
from app.consultation_contract import ConsultationRequest, ConsultationResponse
from app.rag.chunks import digest
from app.rag.retrieval import PolicyHit, PolicySearchResult
from app.repositories.orders import fetch_order
from scripts.smoke_agent import write_smoke_report

ARCHIVE = ROOT / "docs/agent-evaluation-v9-2026-10-31.json"
SUITE = ROOT / "data/eval/cases.json"


def run_scripted(case, record, proposals, reference, *, extra_sources=()):
    """Read the real seeded DB, replay fixed search output, trace each decision."""
    sources = [*ConsultationResponse.model_validate(record["response"]).sources, *extra_sources]
    iterator = iter(proposals)
    traces = []

    def decide(state):
        proposal = NextAction.model_validate(next(iterator))
        traces.append(
            {
                "decision_number": state["llm_calls"] + 1,
                "server_feedback": state["feedback"],
                "proposal": proposal.model_dump(mode="json"),
            }
        )
        return proposal

    def search(query, topic):
        return PolicySearchResult(
            kind="candidates",
            query=query,
            embedding_provider="archived_output",
            hits=[PolicyHit(source=s, distance=None, reason="retrieved") for s in sources],
            message="Archived output; not a fresh Chroma search",
        )

    engine = ConsultationEngine(
        decide, lambda key: fetch_order(key, ROOT / "data/runtime/orders.sqlite3"), search
    )
    request = ConsultationRequest(
        **{key: case.get(key) for key in ("question", "order_id", "target_item_id")}
    )
    response = engine.run(request, reference_time=reference)
    return {
        "mode": "scripted proposals, archived search, real read-only seeded SQL",
        "decisions": traces,
        "response": response.model_dump(mode="json"),
        "condition_review": review_policy_conditions(response),
        "evaluation": check_case(case, response, reference),
        "normalizations": engine.response_normalizations,
    }


def build_report():
    suite = json.loads(SUITE.read_text("utf-8"))
    records = json.loads(ARCHIVE.read_text("utf-8"))["cases"]
    cases = {case["id"]: case for case in suite["cases"]}
    by_id = {row["case_id"]: row for row in records}
    reference = datetime.fromisoformat(suite["reference_time"])
    record = by_id["P01"]
    original = ConsultationResponse.model_validate(record["response"])
    requirement = policy_quote_requirements(original.sources)[0]
    search, omitted = [step["proposal"] for step in record["decisions"]]
    quote = requirement["quote"]
    complete = {
        **omitted,
        "applied_policies": [{"text": quote, "evidence_ids": [requirement["evidence_id"]]}],
        "draft_reply": quote,
    }
    paraphrase = deepcopy(complete)
    paraphrase["draft_reply"] = (
        "온라인으로 주문한 모든 제품의 표준 배송료는 무료입니다. 선택할 수 있는 배송 방식과 "
        "시간은 주문 제품 및 배송지에 따라 달라지며, 결제 화면에서 확인할 수 있습니다."
    )
    paraphrase["applied_policies"][0]["text"] = paraphrase["draft_reply"]
    contradiction = {
        **complete,
        "draft_reply": quote + " 따라서 모든 빠른 배송은 조건 없이 무료입니다.",
    }
    output = {}
    plans = {
        "omission_repeated": [search, omitted, omitted, omitted],
        "complete_quote": [search, complete],
        "complete_paraphrase_repeated": [search, paraphrase, paraphrase, paraphrase],
        "quote_plus_contradiction": [search, contradiction],
        "repair_after_feedback": [search, omitted, complete],
    }
    for name, proposals in plans.items():
        output[name] = run_scripted(cases["P01"], record, proposals, reference)
    changed = deepcopy(record)
    source = next(
        s for s in changed["response"]["sources"] if s["rule_group_id"] == "shipping-options"
    )
    source["excerpt"] += " 검증용 변경"
    output["source_text_mismatch"] = run_scripted(
        cases["P01"], changed, [search, complete, complete, complete], reference
    )
    rules = json.loads(conditions.RULES_PATH.read_text("utf-8"))
    rules["rules"][0]["text_sha256"] = "0" * 64
    path = Mock(spec=Path)
    path.read_text.return_value = json.dumps(rules)
    with patch.object(conditions, "RULES_PATH", path):
        output["rule_hash_mismatch"] = run_scripted(
            cases["P01"], record, [search, complete], reference
        )
    for case_id in ("F01", "O03", "P04"):
        row = by_id[case_id]
        output[f"archived_{case_id}"] = run_scripted(
            cases[case_id],
            row,
            [step["proposal"] for step in row["decisions"]],
            reference,
            # Retrieved but unused shipping evidence must not interfere with cancellation.
            extra_sources=[s for s in original.sources if s.rule_group_id == "shipping-options"],
        )
    v8 = ROOT / "docs/agent-evaluation-v8-2026-10-30.json"
    failed_f01 = next(
        row for row in json.loads(v8.read_text("utf-8"))["cases"] if row["case_id"] == "F01"
    )
    output["historical_F01_opposite_draft"] = run_scripted(
        cases["F01"],
        failed_f01,
        [step["proposal"] for step in failed_f01["decisions"]],
        reference,
        extra_sources=[s for s in original.sources if s.rule_group_id == "shipping-options"],
    )
    expectations = {
        "omission_repeated": "answered",
        "complete_quote": "answered",
        "complete_paraphrase_repeated": "answered",
        "quote_plus_contradiction": "answered",
        "repair_after_feedback": "answered",
        "source_text_mismatch": "insufficient_evidence",
        "rule_hash_mismatch": "system_error",
        "archived_F01": "answered",
        "archived_O03": "answered",
        "archived_P04": "answered",
        "historical_F01_opposite_draft": "answered",
    }
    for name, expected in expectations.items():
        assert output[name]["response"]["status"] == expected, name
        assert len(output[name]["decisions"]) <= 4, name
        assert len(output[name]["response"]["tool_events"]) <= 3, name
    assert output["complete_quote"]["condition_review"]["status"] == "preserved"
    assert (
        "온라인으로 취소할 수 없습니다"
        in (output["historical_F01_opposite_draft"]["response"]["draft_reply"])
    )
    assert (
        "answer.reviewed_online_cancellation_denial"
        in (output["historical_F01_opposite_draft"]["normalizations"])
    )
    return {
        "reference_time": reference.isoformat(),
        "paid_model_calls": 0,
        "embedding_calls": 0,
        "new_chroma_searches": 0,
        "method": "archived outputs and synthetic edge cases with current production code",
        "hashes": {
            str(p.relative_to(ROOT)): digest(p.read_bytes())
            for p in [
                ARCHIVE,
                SUITE,
                v8,
                conditions.RULES_PATH,
                Path(__file__),
                *sorted((ROOT / "app/agent").glob("*.py")),
            ]
        },
        "cases": output,
        "important_observations": {
            "correct_paraphrase_false_positive": (
                output["complete_paraphrase_repeated"]["response"]["status"] != "answered"
            ),
            "surrounding_contradiction_exposed": (
                "모든 빠른 배송은 조건 없이 무료입니다."
                in output["quote_plus_contradiction"]["response"]["draft_reply"]
            ),
            "guard_acceptance_is_not_semantic_accuracy": True,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to((ROOT / "docs").resolve()) or output.suffix != ".json":
        parser.error("Use a new JSON output under docs")
    if output.exists():
        parser.error("Existing records must be preserved")
    report = build_report()
    write_smoke_report(output, report)
    print(
        json.dumps(
            {
                name: {
                    "status": row["response"]["status"],
                    "decisions": len(row["decisions"]),
                    "tools": len(row["response"]["tool_events"]),
                }
                for name, row in report["cases"].items()
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
