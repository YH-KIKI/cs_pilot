"""Same-input offline comparison against the preserved uncommitted v1 source."""

import argparse
import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "docs/fixtures/policy-output-v1-baseline.zip"
BASELINE_SHA256 = "02d852052c84b662a261a41dc41fc607419db60d827433faa8e07328cb7fcc4f"
BAD = "모든 빠른 배송은 조건 없이 무료입니다."


def worker(baseline_root):
    os.environ["AGENT_ALLOW_API"] = "false"
    os.environ["RAG_ALLOW_API"] = "false"
    if baseline_root:
        import app

        app.__path__.insert(0, str(Path(baseline_root) / "app"))
    from app.agent import conditions
    from app.agent.evaluation import check_case
    from app.consultation_contract import ConsultationResponse
    from scripts.verify_policy_condition_outputs import run_scripted

    suite = json.loads((ROOT / "data/eval/cases.json").read_text("utf-8"))
    cases = {case["id"]: case for case in suite["cases"]}
    reference = datetime.fromisoformat(suite["reference_time"])
    records = json.loads((ROOT / "docs/agent-evaluation-v9-2026-10-31.json").read_text("utf-8"))
    by_id = {row["case_id"]: row for row in records["cases"]}
    original = by_id["P01"]
    search, omitted = [d["proposal"] for d in original["decisions"]]
    requirement = conditions.policy_quote_requirements(
        ConsultationResponse.model_validate(original["response"]).sources
    )[0]
    complete = {
        **omitted,
        "draft_reply": requirement["quote"],
        "applied_policies": [
            {"text": requirement["quote"], "evidence_ids": [requirement["evidence_id"]]}
        ],
    }
    results = {}

    def run(name, proposals, record=original, case=cases["P01"], extra_sources=()):
        results[name] = run_scripted(
            case, record, proposals, reference, extra_sources=extra_sources
        )

    for number in range(1, 4):
        raw = json.loads(
            (ROOT / f"docs/p01-v10-3runs-key-renewed/run-{number}.json").read_text("utf-8")
        )
        record = {"response": raw["response"]}
        run(f"paraphrase_{number}", [d["proposal"] for d in raw["decisions"]], record)
    run("omission_repeated", [search, omitted, omitted, omitted])
    run("complete_quote", [search, complete])
    for field in ("draft_reply", "applied_policies", "recommendation"):
        bad = deepcopy(complete)
        if field == "draft_reply":
            bad[field] += " " + BAD
        elif field == "applied_policies":
            bad[field][0]["text"] += " " + BAD
        else:
            bad[field]["text"] += " " + BAD
        run("contradiction_" + field, [search, bad])
    for field, value in (("excerpt", "변경된 본문"), ("source_url", "https://example.com/changed")):
        changed = deepcopy(original)
        source = next(
            s for s in changed["response"]["sources"] if s["rule_group_id"] == "shipping-options"
        )
        source[field] = value
        run("mismatch_" + field, [search, complete, complete, complete], changed)
    rules = json.loads(conditions.RULES_PATH.read_text("utf-8"))
    rules["rules"][0]["text_sha256"] = "0" * 64
    mock_path = Mock(spec=Path)
    mock_path.read_text.return_value = json.dumps(rules)
    with patch.object(conditions, "RULES_PATH", mock_path):
        run("mismatch_registry_hash", [search, complete])
    extra = [
        s
        for s in ConsultationResponse.model_validate(original["response"]).sources
        if s.rule_group_id == "shipping-options"
    ]
    for case_id in ("F01", "O03", "P04"):
        record = by_id[case_id]
        run(case_id, [d["proposal"] for d in record["decisions"]], record, cases[case_id], extra)
    v8 = json.loads((ROOT / "docs/agent-evaluation-v8-2026-10-30.json").read_text("utf-8"))
    record = next(r for r in v8["cases"] if r["case_id"] == "F01")
    run(
        "F01_old_opposite",
        [d["proposal"] for d in record["decisions"]],
        record,
        cases["F01"],
        extra,
    )
    run("last_allowed_decision", [omitted, omitted, search, omitted])
    run("never_search", [omitted] * 5)
    mixed = deepcopy(complete)
    other = next(
        s for s in original["response"]["sources"] if s["rule_group_id"] == "order-tracking"
    )
    mixed["applied_policies"].append(
        {"text": other["excerpt"], "evidence_ids": [other["evidence_id"]]}
    )
    run("unsupported_mixed_policy", [search, mixed])
    look_up = by_id["O01"]["decisions"][0]["proposal"]
    order_case = {**cases["P01"], "order_id": "A01"}
    run("unsupported_order_scope", [look_up, search, complete], original, order_case)

    def exposed(row):
        response = row["response"]
        return BAD in " ".join(
            [
                response.get("draft_reply") or "",
                response["recommendation"]["text"],
                *[p["text"] for p in response["applied_policies"]],
            ]
        )

    paraphrases = [results[f"paraphrase_{number}"] for number in range(1, 4)]
    archived_checks = {
        row["case_id"]: check_case(
            cases[row["case_id"]], ConsultationResponse.model_validate(row["response"]), reference
        )
        for row in records["cases"]
    }
    return {
        "mode": "offline, scripted archived proposals; no live model or embedding",
        "cases": results,
        "metrics": {
            "normal_paraphrase_samples": 3,
            "normal_paraphrase_final_withheld": sum(
                r["response"]["status"] != "answered" for r in paraphrases
            ),
            "normal_paraphrase_unnecessary_reconsiderations": sum(
                bool(d["server_feedback"]) for r in paraphrases for d in r["decisions"]
            ),
            "normal_paraphrase_model_decisions": sum(len(r["decisions"]) for r in paraphrases),
            "normal_paraphrase_tool_calls": sum(
                len(r["response"]["tool_events"]) for r in paraphrases
            ),
            "known_contradiction_samples": 3,
            "known_contradictions_exposed": sum(
                exposed(row) for key, row in results.items() if key.startswith("contradiction_")
            ),
            "known_omission_raw_integrity_alert": conditions.review_policy_conditions(
                ConsultationResponse.model_validate(original["response"])
            )["status"],
            "known_omission_final_status": results["omission_repeated"]["response"]["status"],
            "known_omission_final_quote_complete": requirement["quote"]
            in (results["omission_repeated"]["response"].get("draft_reply") or ""),
            "archived_structural_pass": sum(v["structural_pass"] for v in archived_checks.values()),
        },
        "archived_24_checks": archived_checks,
        "warning": "Fixture labels come from direct source comparison, not a semantic classifier",
    }


def restore_baseline():
    if sha256(BASELINE.read_bytes()).hexdigest() != BASELINE_SHA256:
        raise ValueError("Preserved baseline checksum mismatch")
    destination = (ROOT / "data/runtime" / f"policy-baseline-{BASELINE_SHA256[:16]}").resolve()
    if not destination.is_relative_to((ROOT / "data/runtime").resolve()):
        raise ValueError("Baseline must stay inside the workspace runtime directory")
    with ZipFile(BASELINE) as archive:
        for info in archive.infolist():
            relative = Path(info.filename)
            if (
                relative.parts[:2] != ("app", "agent")
                or len(relative.parts) != 3
                or relative.suffix not in {".py", ".json"}
            ):
                raise ValueError("Unexpected baseline archive member")
            target = destination / relative
            raw = archive.read(info)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.read_bytes() != raw:
                    raise ValueError("Existing baseline copy conflicts; preserve it")
            else:
                with target.open("xb") as stream:
                    stream.write(raw)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--baseline-root", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.baseline_root), ensure_ascii=False))
        return
    if not args.output:
        parser.error("--output is required")
    output = args.output.resolve()
    if (
        not output.is_relative_to((ROOT / "docs").resolve())
        or output.suffix != ".json"
        or output.exists()
    ):
        parser.error("Use a new JSON output under docs")
    baseline = restore_baseline()
    report = {
        "paid_calls": 0,
        "baseline_archive_sha256": BASELINE_SHA256,
        "reference_time": "2026-10-22T12:00:00+09:00",
    }
    for name, extra_args in (("before", ["--baseline-root", str(baseline)]), ("after", [])):
        completed = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "scripts.compare_policy_outputs",
                "--worker",
                *extra_args,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=60,
        )
        report[name] = json.loads(completed.stdout)
    from scripts.smoke_agent import write_smoke_report

    report["current_code_sha256"] = {
        str(p.relative_to(ROOT)): sha256(p.read_bytes()).hexdigest()
        for p in [
            *sorted((ROOT / "app/agent").glob("*.py")),
            ROOT / "app/agent/policy_conditions.json",
            Path(__file__),
        ]
    }
    write_smoke_report(output, report)
    print(
        json.dumps({key: report[key]["metrics"] for key in ("before", "after")}, ensure_ascii=False)
    )


if __name__ == "__main__":
    main()
