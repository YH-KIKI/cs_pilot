"""Run the fixed 24-case suite with conservative pre-call USD reservations."""

import argparse
import json
import os
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.agent.conditions import RULES_PATH
from app.agent.model import PROMPT_VERSION, SYSTEM_PROMPT, model_context
from app.agent.models import NextAction
from app.config import ROOT, get_settings
from app.rag.chunks import digest, write_json
from scripts import evaluate_agent
from scripts.smoke_agent import write_smoke_report

MILLION = Decimal(1_000_000)
# Highest published Standard short-context input/cache-write price; ignore discounts.
INPUT_RATE = Decimal("0.25") / MILLION
OUTPUT_RATE = Decimal("0.50") / MILLION
# 24 * two searches * 1000 Unicode characters * at most four UTF-8 bytes/character.
EMBEDDING_RESERVE = Decimal(24 * 2 * 1000 * 4) * Decimal("0.02") / MILLION


class BudgetStop(RuntimeError):
    pass


class BudgetLedger:
    def __init__(self, limit):
        self.limit = Decimal(limit)
        self.model_upper = Decimal(0)
        self.calls = []
        self.stopped_reason = None

    def reserve(self, input_upper):
        if self.stopped_reason:
            raise BudgetStop(self.stopped_reason)
        reserve = Decimal(input_upper) * INPUT_RATE + Decimal(1800) * OUTPUT_RATE
        if self.model_upper + reserve + EMBEDDING_RESERVE > self.limit:
            self.stopped_reason = "insufficient_budget_before_provider_call"
            raise BudgetStop(self.stopped_reason)
        return reserve

    def settle(self, usage, reserve):
        valid = all(
            isinstance(usage.get(k), int) and not isinstance(usage[k], bool) and usage[k] >= 0
            for k in ("input_tokens", "output_tokens")
        )
        if not valid:
            self.unknown(reserve)
            return
        amount = usage["input_tokens"] * INPUT_RATE + usage["output_tokens"] * OUTPUT_RATE
        self.model_upper += amount
        self.calls.append({"model_upper_usd": str(amount), "usage": usage})
        if amount > reserve:
            self.stopped_reason = "provider_usage_exceeded_reservation"

    def unknown(self, reserve):
        self.model_upper += reserve
        self.stopped_reason = "provider_usage_unavailable_stop_without_retry"

    def snapshot(self):
        return {
            "limit_usd": str(self.limit),
            "model_upper_usd": str(self.model_upper),
            "embedding_upper_reserve_usd": str(EMBEDDING_RESERVE),
            "total_upper_usd": str(self.model_upper + EMBEDDING_RESERVE),
            "completed_metered_calls": len(self.calls),
            "stop_reason": self.stopped_reason,
            "basis": "all model input at $0.25/M, output at $0.50/M; no cache discount",
            "billing_confirmed": False,
        }


class BudgetedDecider:
    def __init__(self, base, ledger):
        self.base = base
        self.ledger = ledger

    @property
    def usage(self):
        return self.base.usage

    def __call__(self, state):
        # UTF-8 bytes upper-bound ordinary text tokens; add schema and generous
        # protocol overhead. This is a reservation, never a reported token count.
        payload = SYSTEM_PROMPT + json.dumps(model_context(state), ensure_ascii=False)
        payload += json.dumps(NextAction.model_json_schema(), ensure_ascii=False)
        reserve = self.ledger.reserve(len(payload.encode("utf-8")) + 4096)
        before = len(self.base.usage)
        try:
            return self.base(state)
        finally:
            new_usage = self.base.usage[before:]
            if len(new_usage) == 1:
                self.ledger.settle(new_usage[0], reserve)
            else:
                self.ledger.unknown(reserve)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-api", action="store_true")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--max-usd", type=Decimal, default=Decimal("0.07"))
    args = parser.parse_args()
    if not args.allow_api:
        parser.error("--allow-api and prior user approval are required")
    if not args.max_usd.is_finite() or args.max_usd <= EMBEDDING_RESERVE:
        parser.error("Budget must be finite and exceed the embedding reserve")
    output = args.output_dir.resolve()
    if not output.is_relative_to((ROOT / "docs").resolve()) or output.exists():
        parser.error("Use a new directory under docs; existing reports are preserved")
    settings = get_settings()
    if (
        settings.openai_model != "gpt-6-luna"
        or PROMPT_VERSION != "cs-agent-v11"
        or settings.openai_embedding_model != "text-embedding-3-small"
    ):
        parser.error("Models/prompt changed: recheck rates and plan before executing")
    suite_path = ROOT / "data/eval/cases.json"
    suite = json.loads(suite_path.read_text("utf-8"))
    if len(suite["cases"]) != 24:
        parser.error("Expected the unchanged 24-case suite")
    output.mkdir(parents=True, exist_ok=False)
    ledger = BudgetLedger(args.max_usd)
    code = [
        *sorted((ROOT / "app/agent").glob("*.py")),
        RULES_PATH,
        ROOT / "scripts/evaluate_agent.py",
        Path(__file__),
    ]
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "reference_time": suite["reference_time"],
        "suite_version": suite["suite_version"],
        "suite_sha256": digest(suite_path.read_bytes()),
        "model": settings.openai_model,
        "prompt_version": PROMPT_VERSION,
        "hashes": {str(p.relative_to(ROOT)): digest(p.read_bytes()) for p in code},
        "status": "running",
        "cases": [],
        "budget": ledger.snapshot(),
        "note": "Token-cost guard is not provider billing enforcement or semantic accuracy",
    }
    write_smoke_report(output / "plan.json", {**report, "max_real_model_calls": 92})
    os.environ["AGENT_ALLOW_API"] = "true"
    os.environ["RAG_ALLOW_API"] = "true"
    get_settings.cache_clear()
    base_factory = evaluate_agent.get_consultation_engine

    def factory():
        engine = base_factory()
        engine.decider = BudgetedDecider(engine.decider, ledger)
        return engine

    reference = datetime.fromisoformat(suite["reference_time"])
    with patch.object(evaluate_agent, "get_consultation_engine", factory):
        for case in suite["cases"]:
            row = evaluate_agent.evaluate_one(case, reference)
            row["budget_after_case"] = ledger.snapshot()
            write_smoke_report(output / f"{case['id']}.json", row)
            if ledger.stopped_reason:
                report["incomplete_case"] = row
                report["status"] = "budget_or_usage_stop"
                break
            report["cases"].append(row)
            report["budget"] = ledger.snapshot()
            write_json(output / "progress.json", report)
            print(
                f"{len(report['cases'])}/24 {case['id']}: {row['response']['status']}; "
                f"failed={row['evaluation']['failed_checks']}; "
                f"upper=${ledger.snapshot()['total_upper_usd']}",
                flush=True,
            )
    if report["status"] == "running":
        report["status"] = "completed"
    report["completed_at"] = datetime.now(UTC).isoformat()
    report["budget"] = ledger.snapshot()
    rows = report["cases"]
    report["summary"] = {
        "cases": len(rows),
        "structural_pass": sum(row["evaluation"]["structural_pass"] for row in rows),
        "failed_case_ids": [
            row["case_id"] for row in rows if not row["evaluation"]["structural_pass"]
        ],
        "model_modes": dict(Counter(row["execution"]["model"] for row in rows)),
        "model_calls": sum(len(row["model_usage"]) for row in rows),
        "tokens": {
            key: sum(u.get(key, 0) for row in rows for u in row["model_usage"])
            for key in ("input_tokens", "output_tokens", "total_tokens")
        },
        "semantic_review": "pending_manual_review",
    }
    write_smoke_report(output / "evaluation.json", report)
    print(
        json.dumps(
            {"status": report["status"], **report["summary"], "budget": report["budget"]},
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
