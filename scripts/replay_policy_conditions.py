"""Offline replay of archived proposals/sources; never initializes an API client."""

import argparse
import json
from datetime import datetime
from pathlib import Path

from app.agent.conditions import RULES_PATH, policy_quote_requirements
from app.agent.evaluation import check_case
from app.agent.graph import ConsultationEngine
from app.agent.model import PROMPT_VERSION
from app.agent.models import NextAction
from app.config import ROOT
from app.consultation_contract import ConsultationRequest, ConsultationResponse
from app.rag.chunks import digest
from app.rag.retrieval import PolicyHit, PolicySearchResult
from scripts.smoke_agent import write_smoke_report

ARCHIVE = ROOT / "docs/agent-evaluation-v9-2026-10-31.json"
SUITE = ROOT / "data/eval/cases.json"


def replay_engine(record: dict, proposals: list[dict]):
    """Real graph with archived retrieval and scripted decisions, not a new model run."""
    original = ConsultationResponse.model_validate(record["response"])
    iterator = iter(proposals)
    states = []

    def decide(state):
        states.append(state)
        return NextAction.model_validate(next(iterator))

    def lookup(order_id):
        raise AssertionError("This policy-only replay must not look up orders")

    def search(query, topic):
        return PolicySearchResult(
            kind="candidates",
            query=query,
            hits=[PolicyHit(source=s, distance=None, reason="retrieved") for s in original.sources],
            embedding_provider="stored_v9_sources",
            message="Archived retrieval output, not a new Chroma search",
        )

    return ConsultationEngine(decide, lookup, search), states


def build_report() -> dict:
    archive = json.loads(ARCHIVE.read_text("utf-8"))
    suite = json.loads(SUITE.read_text("utf-8"))
    reference = datetime.fromisoformat(suite["reference_time"])
    by_id = {case["id"]: case for case in suite["cases"]}
    archived_checks = [
        {
            "case_id": row["case_id"],
            "evaluation": check_case(
                by_id[row["case_id"]],
                ConsultationResponse.model_validate(row["response"]),
                reference,
            ),
        }
        for row in archive["cases"]
    ]
    record = next(row for row in archive["cases"] if row["case_id"] == "P01")
    original = ConsultationResponse.model_validate(record["response"])
    requirement = policy_quote_requirements(original.sources)[0]
    search, finish = [row["proposal"] for row in record["decisions"]]
    # A scripted, source-derived positive fixture; this is NOT an observed LLM repair.
    repaired = {
        **finish,
        "applied_policies": [
            {"text": requirement["quote"], "evidence_ids": [requirement["evidence_id"]]}
        ],
        "draft_reply": requirement["quote"],
    }
    scenarios = {}
    for name, proposals in {
        "stored_omission_repeated": [search, finish, finish, finish],
        "scripted_source_quote_repair": [search, finish, repaired],
    }.items():
        engine, states = replay_engine(record, proposals)
        response = engine.run(
            ConsultationRequest(question=record["question"]), reference_time=reference
        )
        scenarios[name] = {
            "scripted_decisions": len(states),
            "feedback": [state["feedback"] for state in states if state["feedback"]],
            "response": response.model_dump(mode="json"),
            "evaluation": check_case(by_id["P01"], response, reference),
        }
    code_paths = sorted((ROOT / "app/agent").glob("*.py")) + [Path(__file__)]
    return {
        "execution": "offline archived-output replay and scripted correction",
        "actual_work_date": "2026-12-19",
        "reference_time": suite["reference_time"],
        "prompt_version": PROMPT_VERSION,
        "paid_model_calls": 0,
        "embedding_calls": 0,
        "new_chroma_searches": 0,
        "hashes": {
            str(p.relative_to(ROOT)): digest(p.read_bytes())
            for p in [
                ARCHIVE,
                SUITE,
                RULES_PATH,
                ROOT / "artifacts/policy_chunks.jsonl",
                *code_paths,
            ]
        },
        "archived_outputs_rechecked": archived_checks,
        "archived_structural_pass": sum(
            row["evaluation"]["structural_pass"] for row in archived_checks
        ),
        "archived_quote_review_required": [
            row["case_id"]
            for row in archived_checks
            if row["evaluation"]["policy_condition_review"]["status"] == "review_required"
        ],
        "original_p01": record,
        "reviewed_requirement": requirement,
        "scenarios": scenarios,
        "limitations": [
            "24 archived outputs rechecked; no fresh 24-case model/retrieval regression",
            "Positive repair is scripted from the source, not a real model observation",
            "Quote preservation is not semantic accuracy or surrounding-claim verification",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to((ROOT / "docs").resolve()) or output.suffix != ".json":
        parser.error("--output must be a new JSON file under docs")
    if output.exists():
        parser.error("Preserve existing reports; choose a new output filename")
    report = build_report()
    try:
        write_smoke_report(output, report)
    except FileExistsError:
        parser.error("Report appeared during replay; it was not overwritten")
    print(
        json.dumps(
            {
                "archived_structural_pass": report["archived_structural_pass"],
                "archived_quote_review_required": report["archived_quote_review_required"],
                "scenarios": {
                    name: row["response"]["status"] for name, row in report["scenarios"].items()
                },
                "paid_model_calls": 0,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
