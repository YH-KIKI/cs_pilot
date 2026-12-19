"""Source-bound output ownership for reviewed units; not a natural-language judge."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from app.consultation_contract import (
    AppliedPolicy,
    ConsultationResponse,
    ContractModel,
    PolicySource,
    Recommendation,
)
from app.rag.chunks import load_chunks

RULES_PATH = Path(__file__).with_name("policy_conditions.json")


class QuoteRule(ContractModel):
    requirement_id: str = Field(min_length=1)
    rule_group_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_url: str = Field(min_length=1)
    paragraph_index: int = Field(ge=0, strict=True)
    output_scope: Literal["general_policy_only"]


class QuoteRules(ContractModel):
    version: Literal["reviewed-quotes-v1"]
    rules: list[QuoteRule] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_requirements(self):
        ids = [rule.requirement_id for rule in self.rules]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate policy quote requirement")
        return self


def policy_quote_requirements(sources: list[PolicySource]) -> list[dict]:
    """Expose reviewed paragraphs only for retrieved candidates; application is separate."""
    if not sources:
        return []
    rules = QuoteRules.model_validate_json(RULES_PATH.read_text("utf-8"))
    chunks, _ = load_chunks()
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    requirements = []
    for rule in rules.rules:
        chunk = by_id[rule.chunk_id]
        if (
            chunk.rule_group_id != rule.rule_group_id
            or chunk.document_id != rule.document_id
            or chunk.text_sha256 != rule.text_sha256
            or str(chunk.source_url) != rule.source_url
        ):
            raise ValueError("Reviewed quote rule does not match the frozen policy")
        quote = chunk.text.splitlines()[rule.paragraph_index].strip()
        if not quote:
            raise ValueError("Reviewed quote paragraph is empty")
        for source in sources:
            if source.rule_group_id != rule.rule_group_id:
                continue
            verified = (
                source.chunk_id == chunk.chunk_id
                and source.document_id == chunk.document_id
                and source.source_url == chunk.source_url
                and source.title == chunk.title
                and source.heading == chunk.heading
                and source.collected_at == chunk.collected_at
                and source.effective_date == chunk.effective_date
                and sha256(source.excerpt.encode("utf-8")).hexdigest() == rule.text_sha256
            )
            requirements.append(
                {
                    "requirement_id": rule.requirement_id,
                    "evidence_id": source.evidence_id,
                    "rule_group_id": rule.rule_group_id,
                    "when": "only_when_applied",
                    "output_scope": rule.output_scope,
                    "output_owner": "server",
                    "verified": verified,
                    "quote": quote if verified else None,
                }
            )
    return requirements


@dataclass(frozen=True)
class PolicyProjection:
    response: ConsultationResponse
    requirement_ids: tuple[str, ...] = ()
    reason: str = "not_applicable"


def _withhold(response, status, message, ids, reason):
    value = ConsultationResponse.model_validate(
        {
            **response.model_dump(),
            "status": status,
            "applied_policies": [],
            "recommendation": Recommendation(text=message, evidence_ids=[]),
            "draft_reply": None,
            "missing_fields": [],
        }
    )
    return PolicyProjection(value, ids, reason)


def project_reviewed_policy(response: ConsultationResponse) -> PolicyProjection:
    """Own all answer text only for verified, fully covered general-policy answers.

    Never classify a paraphrase or contradiction. Do not copy any free model text
    into this surface. Unsupported mixed/order scopes fail closed, preserving facts.
    """
    if response.status != "answered":
        return PolicyProjection(response)
    try:
        requirements = policy_quote_requirements(response.sources)
    except (OSError, ValueError, KeyError, IndexError):
        return _withhold(
            response,
            "system_error",
            "검수된 정책 출력 자료를 확인하지 못했습니다.",
            (),
            "rules_unavailable",
        )
    applied_ids = {key for policy in response.applied_policies for key in policy.evidence_ids}
    cited_ids = applied_ids | set(response.recommendation.evidence_ids)
    active = [rule for rule in requirements if rule["evidence_id"] in cited_ids]
    if not active:
        return PolicyProjection(response)
    ids = tuple(rule["requirement_id"] for rule in active)
    if any(not rule["verified"] for rule in active):
        return _withhold(
            response,
            "insufficient_evidence",
            "적용 출처가 검수 자료와 일치하지 않아 초안을 보류했습니다.",
            ids,
            "source_mismatch",
        )
    covered = {rule["evidence_id"] for rule in active}
    if (
        response.order_result.kind != "not_requested"
        or response.missing_fields
        or not applied_ids.issubset(covered)
        or not set(response.recommendation.evidence_ids).issubset(covered)
    ):
        return _withhold(
            response,
            "insufficient_evidence",
            "주문별 또는 혼합 정책 답변을 검수 안내만으로 구성할 수 없습니다. "
            "상담원이 원문을 확인해 주세요.",
            ids,
            "unsupported_scope",
        )
    # Source order and registry order define stable output, with no case/question lookup.
    policies = [
        AppliedPolicy(
            text="\n".join(
                rule["quote"] for rule in active if rule["evidence_id"] == source.evidence_id
            ),
            evidence_ids=[source.evidence_id],
        )
        for source in response.sources
        if source.evidence_id in covered
    ]
    quote = "\n\n".join(policy.text for policy in policies)
    value = ConsultationResponse.model_validate(
        {
            **response.model_dump(),
            "applied_policies": policies,
            "recommendation": Recommendation(
                text="다음 공개 정책을 기준으로 안내하세요.\n" + quote,
                evidence_ids=[
                    source.evidence_id
                    for source in response.sources
                    if source.evidence_id in covered
                ],
            ),
            "draft_reply": quote,
        }
    )
    return PolicyProjection(value, ids, "source_projection")


def review_policy_conditions(response: ConsultationResponse) -> dict:
    """Audit server-owned output integrity, including all surrounding free-text fields.

    This is not a judgment of raw prose meaning. The graph projects before auditing.
    """
    projection = project_reviewed_policy(response)
    result = {
        "method": "source-projection-v2",
        "status": "not_applicable",
        "checked_requirements": list(projection.requirement_ids),
        "issues": [],
        "semantic_accuracy_assessed": False,
    }
    if projection.reason == "not_applicable":
        return result
    if projection.reason == "rules_unavailable":
        return {**result, "status": "rules_unavailable"}
    if projection.reason != "source_projection":
        return {
            **result,
            "status": "review_required",
            "issues": [{"code": projection.reason, "unverified_fields": []}],
        }
    changed = [
        field
        for field in ("applied_policies", "recommendation", "draft_reply")
        if getattr(response, field) != getattr(projection.response, field)
    ]
    return {
        **result,
        "status": "review_required" if changed else "preserved",
        "issues": [{"code": "noncanonical_output", "unverified_fields": changed}]
        if changed
        else [],
    }
