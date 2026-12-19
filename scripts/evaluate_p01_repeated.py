"""Approval-gated P01 x3 runner; captures proposals, feedback, sources and usage."""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from app.agent.conditions import RULES_PATH, review_policy_conditions
from app.agent.evaluation import check_case
from app.agent.model import PROMPT_VERSION, model_context
from app.agent.service import get_consultation_engine
from app.config import ROOT, get_settings
from app.consultation_contract import ConsultationRequest, ConsultationResponse
from app.rag.chunks import digest
from scripts.smoke_agent import write_smoke_report


def proposal_review(state, proposal):
    if proposal.action != "finish" or proposal.status != "answered":
        return {"status": "not_an_answer_proposal", "semantic_accuracy_assessed": False}
    try:
        response = ConsultationResponse(
            request_id=state["request_id"],
            reference_time=state["reference_time"],
            status=proposal.status,
            order_result=state["order_result"],
            sources=state["sources"],
            applied_policies=proposal.applied_policies,
            recommendation=proposal.recommendation,
            draft_reply=proposal.draft_reply,
            missing_fields=proposal.missing_fields,
            tool_events=state["tool_events"],
        )
    except ValueError:
        return {"status": "invalid_response_contract", "semantic_accuracy_assessed": False}
    return review_policy_conditions(response)


def run_once(case, reference):
    engine = get_consultation_engine()
    base = engine.decider
    traces = []

    def decide(state):
        trace = {
            "decision_number": state["llm_calls"] + 1,
            "input_context": model_context(state),
            "server_feedback": state["feedback"],
            "proposal": None,
        }
        traces.append(trace)
        proposal = base(state)
        trace["proposal"] = proposal.model_dump(mode="json")
        trace["condition_review"] = proposal_review(state, proposal)
        return proposal

    engine.decider = decide
    response = engine.run(
        ConsultationRequest(
            **{key: case.get(key) for key in ("question", "order_id", "target_item_id")}
        ),
        reference_time=reference,
    )
    answers = [
        row
        for row in traces
        if row["proposal"]
        and row["proposal"]["action"] == "finish"
        and row["proposal"]["status"] == "answered"
    ]
    quote_feedback = [
        row for row in traces if "policy_quote_requirements" in (row["server_feedback"] or "")
    ]
    return {
        "execution": f"real {PROMPT_VERSION} model and Chroma tool; fresh graph per run",
        "decisions": traces,
        "first_model_proposal": traces[0] if traces else None,
        "first_answer_proposal": answers[0] if answers else None,
        "condition_reconsiderations": len(quote_feedback),
        "all_feedback_count": sum(bool(row["server_feedback"]) for row in traces),
        "model_decisions": len(traces),
        "tool_calls": len(response.tool_events),
        "response": response.model_dump(mode="json"),
        "evaluation": check_case(case, response, reference),
        "model_usage": base.usage,
        "token_totals": {
            key: sum(u.get(key, 0) for u in base.usage)
            for key in ("input_tokens", "output_tokens", "total_tokens")
        },
        "model_error": engine.last_model_error,
        "response_error": engine.last_response_error,
        "response_normalizations": engine.response_normalizations,
        "proposal_audit_kind": "server_output_integrity_not_semantic_accuracy",
        "manual_semantic_review": {
            "status": "pending_manual_review",
            "checks": [
                "standard delivery free for all online orders",
                "options and times depend on products and delivery address",
                "checkout confirmation; no unconditional free fast-delivery claim",
                "source fidelity, contradictions, relevance and citation consistency",
            ],
        },
        "embedding_usage": (
            "not exposed by existing tool; distinguish cached search from new billing"
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-api", action="store_true")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if not args.allow_api:
        parser.error("Paid model/embedding evaluation requires separate approval and --allow-api")
    output = args.output_dir.resolve()
    if not output.is_relative_to((ROOT / "docs").resolve()) or output.exists():
        parser.error("Use a new output directory under docs; existing output is preserved")
    suite_path = ROOT / "data/eval/cases.json"
    suite = json.loads(suite_path.read_text("utf-8"))
    case = next(c for c in suite["cases"] if c["id"] == "P01")
    reference = datetime.fromisoformat(suite["reference_time"])
    settings = get_settings()
    if settings.openai_model != "gpt-6-luna" or PROMPT_VERSION != "cs-agent-v11":
        parser.error(
            "This reviewed plan is for gpt-6-luna / cs-agent-v11; reassess before changing"
        )
    if not settings.openai_api_key.get_secret_value().strip():
        parser.error("Configure the local API key without putting it into chat")
    if not (ROOT / "data/runtime/chroma/index_manifest.json").exists():
        parser.error("Restore the frozen Chroma index offline before starting")
    # Reserve the complete output location before enabling any provider.
    output.mkdir(parents=True, exist_ok=False)
    fingerprints = {
        str(p.relative_to(ROOT)): digest(p.read_bytes())
        for p in [
            suite_path,
            RULES_PATH,
            ROOT / "artifacts/policy_chunks.jsonl",
            ROOT / "artifacts/index_manifest.json",
            Path(__file__),
            *sorted((ROOT / "app/agent").glob("*.py")),
        ]
    }
    write_smoke_report(
        output / "plan.json",
        {
            "started_at": datetime.now(UTC).isoformat(),
            "reference_time": reference.isoformat(),
            "case_id": "P01",
            "question": case["question"],
            "runs": 3,
            "model": settings.openai_model,
            "prompt_version": PROMPT_VERSION,
            "hashes": fingerprints,
            "max_model_calls": 12,
            "max_searches": 6,
            "note": "No automatic reruns; no feedback does not demonstrate repair ability",
        },
    )
    os.environ["AGENT_ALLOW_API"] = "true"
    os.environ["RAG_ALLOW_API"] = "true"
    get_settings.cache_clear()
    for index in range(1, 4):
        report = run_once(case, reference)
        report["run"] = index
        report["completed_at"] = datetime.now(UTC).isoformat()
        write_smoke_report(output / f"run-{index}.json", report)
        print(
            json.dumps(
                {
                    "run": index,
                    "status": report["response"]["status"],
                    "tokens": report["token_totals"],
                    "condition_reconsiderations": report["condition_reconsiderations"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        if report["response"]["status"] == "system_error":
            print("Stopped after system error; preserve output and inspect before spending more")
            break


if __name__ == "__main__":
    main()
