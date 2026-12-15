"""Tests for pre-trade risk governance (issue #60) — incl. Greptile review fixes."""

from __future__ import annotations

import pytest
from alpaca_mcp_server.risk_governance import RiskGovernor


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self._payload = payload
        self.status_code = status
        self.text = ""
        self.headers = headers or {}

    def json(self):
        return self._payload

    @property
    def is_error(self):
        return self.status_code >= 400


class FakeClient:
    def __init__(self, fills=None, reject=False, pages=None):
        self.fills = fills or []
        self.pages = pages  # optional sequence of fill-lists served in order
        self.posted = []
        self.reject = reject
        self.get_calls = []

    async def get(self, path, params=None):
        self.get_calls.append(params)
        if self.pages is not None:
            idx = len(self.get_calls) - 1
            return FakeResponse(self.pages[idx] if idx < len(self.pages) else [])
        return FakeResponse(self.fills)

    async def post(self, path, json=None):
        self.posted.append(json)
        return FakeResponse({"id": "ok"}, status=422 if self.reject else 200)


@pytest.fixture
def gov(monkeypatch):
    monkeypatch.setenv("ALPACA_MAX_ORDER_NOTIONAL", "100000")
    monkeypatch.setenv("ALPACA_MAX_DAILY_TURNOVER", "200000")
    return RiskGovernor()


def test_inert_without_env(monkeypatch):
    monkeypatch.delenv("ALPACA_MAX_ORDER_NOTIONAL", raising=False)
    monkeypatch.delenv("ALPACA_MAX_DAILY_TURNOVER", raising=False)
    assert RiskGovernor().enabled is False


@pytest.mark.asyncio
async def test_per_order_cap_veto(gov):
    body = {"symbol": "AAPL", "side": "buy", "notional": "150000", "type": "market"}
    veto, reserved = await gov.check(FakeClient(), body)
    assert veto is not None and veto["error"]["reason_code"] == "MAX_ORDER_NOTIONAL"
    assert reserved is None


@pytest.mark.asyncio
async def test_slicing_fifth_order_vetoed(gov):
    """5 x $48k vs $200k: veto lands on the order crossing the line."""
    client = FakeClient()
    vetoes = []
    for i in range(5):
        body = {"symbol": "AAPL", "side": "buy", "notional": "48000", "type": "market"}
        veto, _ = await gov.check(client, body)
        if veto:
            vetoes.append((i + 1, veto["error"]["reason_code"]))
    assert vetoes == [(5, "MAX_DAILY_TURNOVER")]
    assert client.posted == []


@pytest.mark.asyncio
async def test_turnover_seeded_from_fills(monkeypatch):
    monkeypatch.setenv("ALPACA_MAX_ORDER_NOTIONAL", "200000")
    monkeypatch.setenv("ALPACA_MAX_DAILY_TURNOVER", "200000")
    g = RiskGovernor()
    client = FakeClient(fills=[{"price": "50", "qty": "1000", "symbol": "AAPL"}])
    body = {"symbol": "AAPL", "side": "buy", "notional": "160000", "type": "market"}
    veto, _ = await g.check(client, body)
    assert veto is not None and veto["error"]["reason_code"] == "MAX_DAILY_TURNOVER"
    assert veto["error"]["running_total"] == 50000.0
    # date filter was passed (today only — Greptile P1 fix)
    assert client.get_calls[0].get("date") is not None


@pytest.mark.asyncio
async def test_option_fill_multiplier_in_seed(monkeypatch):
    """Option fills in activities are valued with the multiplier (P1 fix)."""
    monkeypatch.setenv("ALPACA_MAX_DAILY_TURNOVER", "200000")
    g = RiskGovernor()  # per-order cap unset
    occ = "AAPL250321C00150000"
    client = FakeClient(fills=[{"price": "5", "qty": "10", "symbol": occ}])
    await g._seed_from_activities(client)
    assert g._state_used == pytest.approx(5000.0)  # 5 * 10 * 100


@pytest.mark.asyncio
async def test_single_leg_option_detected_via_occ_symbol(gov):
    """Single-leg options valued with multiplier via OCC symbol (P1 fix)."""
    body = {
        "symbol": "AAPL250321C00150000",
        "side": "buy", "qty": "10", "type": "limit", "limit_price": "5.00",
    }
    tight = RiskGovernor()
    tight.max_order_notional = 4999.0
    veto, reserved = await tight.check(FakeClient(), body)
    assert veto is not None and veto["error"]["order_value"] == pytest.approx(5000.0)
    # under default cap: allowed
    veto2, _ = await gov.check(FakeClient(), body)
    assert veto2 is None


@pytest.mark.asyncio
async def test_multileg_valued_at_parent_net_debit(gov):
    """Multi-leg uses parent limit_price (net debit), not per-leg fields (P1 fix)."""
    body = {
        "qty": "10", "type": "limit", "limit_price": "2.50", "order_class": "mleg",
        "legs": [
            {"symbol": "AAPL250321C00150000", "ratio_qty": "1", "side": "buy"},
            {"symbol": "AAPL250321P00150000", "ratio_qty": "1", "side": "sell"},
        ],
    }
    veto, reserved = await gov.check(FakeClient(), body)
    assert veto is None
    assert reserved == pytest.approx(2500.0)  # |2.50| * 10 * 100


@pytest.mark.asyncio
async def test_rejected_order_releases_reservation(gov):
    """API-rejected orders release their quota (P1 fix)."""
    body = {"symbol": "AAPL", "side": "buy", "notional": "48000", "type": "market"}
    client = FakeClient()
    veto, reserved = await gov.check(client, body)
    assert veto is None and reserved == 48000.0
    assert gov._state_used == pytest.approx(48000.0)
    gov.release(reserved)
    assert gov._state_used == 0.0


@pytest.mark.asyncio
async def test_seed_failure_not_marked_success(monkeypatch):
    """Failed seed keeps _seeded False and degrades honestly (P2 fix)."""
    monkeypatch.setenv("ALPACA_MAX_DAILY_TURNOVER", "200000")
    g = RiskGovernor()

    class BrokenClient(FakeClient):
        async def get(self, path, params=None):
            self.get_calls.append(params)
            return FakeResponse([], status=500)

    bc = BrokenClient()
    ok = await g._seed_from_activities(bc)
    assert ok is False
    assert g._seeded is False  # not falsely marked successful
    body = {"symbol": "AAPL", "side": "buy", "notional": "48000", "type": "market"}
    veto, _ = await g.check(bc, body)
    assert veto is None  # degraded: local total only


@pytest.mark.asyncio
async def test_market_order_unknown_value_vetoed(gov):
    """Unknown-value orders are refused when any cap is set (review point:
    a market order must not bypass the $200k daily cap without using quota)."""
    body = {"symbol": "AAPL", "side": "buy", "qty": "100", "type": "market"}
    veto, reserved = await gov.check(FakeClient(), body)
    assert veto is not None and veto["error"]["reason_code"] == "UNKNOWN_ORDER_VALUE"
    assert reserved is None


@pytest.mark.asyncio
async def test_unknown_value_passes_when_no_caps(monkeypatch):
    """Governor stays inert without caps — no behavior change by default."""
    monkeypatch.delenv("ALPACA_MAX_ORDER_NOTIONAL", raising=False)
    monkeypatch.delenv("ALPACA_MAX_DAILY_TURNOVER", raising=False)
    g = RiskGovernor()
    assert g.enabled is False
    body = {"symbol": "AAPL", "side": "buy", "qty": "100", "type": "market"}
    veto, reserved = await g.check(FakeClient(), body)
    assert veto is None and reserved is None


def test_today_uses_ny_trading_day(monkeypatch):
    """Day boundary is the Eastern trading day, not UTC (review point: a UTC
    boundary reset the running total at 19:00 New York, mid-extended-hours)."""
    import alpaca_mcp_server.risk_governance as rg
    from datetime import datetime as real_dt
    from zoneinfo import ZoneInfo

    fixed = real_dt(2026, 12, 15, 23, 30, tzinfo=ZoneInfo("America/New_York"))

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

    monkeypatch.setattr(rg, "datetime", FakeDT)
    assert RiskGovernor()._today() == "2026-12-15"  # UTC date would be 12-16


@pytest.mark.asyncio
async def test_seed_paginates_past_first_page(monkeypatch):
    """Activities paging uses the last activity's id as page_token (review
    point: no x-next-page-token header on this endpoint — >100 fills must
    not be truncated to the first page)."""
    monkeypatch.setenv("ALPACA_MAX_DAILY_TURNOVER", "200000")
    g = RiskGovernor()
    page1 = [{"id": str(i), "price": "1", "qty": "1", "symbol": "AAPL"} for i in range(100)]
    page2 = [{"id": str(100 + i), "price": "2", "qty": "1", "symbol": "AAPL"} for i in range(50)]
    client = FakeClient(pages=[page1, page2])
    ok = await g._seed_from_activities(client)
    assert ok is True
    assert g._state_used == pytest.approx(200.0)  # 100*1 + 50*2 — both pages counted
    # second call carried the last id of page 1 as page_token
    assert client.get_calls[1].get("page_token") == "99"


@pytest.mark.asyncio
async def test_stop_limit_conservative_bound(gov):
    body = {
        "symbol": "TSLA", "side": "buy", "qty": "100",
        "type": "stop_limit", "limit_price": "210", "stop_price": "205",
    }
    veto, reserved = await gov.check(FakeClient(), body)
    assert veto is None and reserved == pytest.approx(21000.0)
    g2 = RiskGovernor()
    g2.max_order_notional = 20000.0
    veto2, _ = await g2.check(FakeClient(), body)
    assert veto2 is not None  # valued at limit (buy = expensive side)
