from decimal import Decimal

import pytest

from scripts.evaluate_agent_budgeted import (
    EMBEDDING_RESERVE,
    BudgetedDecider,
    BudgetLedger,
    BudgetStop,
)


def test_reservation_blocks_before_call_and_does_not_record_spending():
    ledger = BudgetLedger(EMBEDDING_RESERVE + Decimal("0.0001"))
    with pytest.raises(BudgetStop):
        ledger.reserve(1000)
    assert ledger.model_upper == 0 and not ledger.calls
    assert ledger.stopped_reason == "insufficient_budget_before_provider_call"


def test_settlement_uses_conservative_input_rate_and_releases_unused_reservation():
    ledger = BudgetLedger("0.07")
    reserve = ledger.reserve(20000)
    ledger.settle({"input_tokens": 4000, "output_tokens": 100}, reserve)
    assert ledger.model_upper == Decimal("0.00105")
    assert not ledger.stopped_reason
    assert ledger.model_upper + EMBEDDING_RESERVE < ledger.limit


def test_unknown_usage_consumes_reservation_and_stops():
    ledger = BudgetLedger("0.07")
    reserve = ledger.reserve(20000)
    ledger.settle({}, reserve)
    assert ledger.model_upper == reserve
    assert ledger.stopped_reason == "provider_usage_unavailable_stop_without_retry"
    with pytest.raises(BudgetStop):
        ledger.reserve(1)
    assert ledger.model_upper == reserve


def test_wrapper_never_calls_provider_when_budget_insufficient(monkeypatch):
    class Base:
        usage = []

        def __call__(self, state):
            raise AssertionError("Provider must not be called")

    monkeypatch.setattr("scripts.evaluate_agent_budgeted.model_context", lambda state: {})
    ledger = BudgetLedger(EMBEDDING_RESERVE)
    with pytest.raises(BudgetStop):
        BudgetedDecider(Base(), ledger)({})
    assert not ledger.calls
