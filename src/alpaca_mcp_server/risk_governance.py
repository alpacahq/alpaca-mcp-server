"""
Pre-trade risk governance for order placement (issue #60).

Process-local policy checks that run in `_post_order` BEFORE any order
reaches the Alpaca API. Configuration is env-var driven; with no vars set
the module is inert and existing behavior is unchanged.

Design notes (from the #60 thread):

- Orders are valued at their *worst plausible fill*, not ``qty * limit_price``.
  Options use a contract multiplier (default 100, overridable); multi-leg
  orders are valued at the parent net debit/credit limit when present.
- The daily turnover cap applies to a *running total*, so order slicing
  (e.g. five $48k orders under a $200k cap) is vetoed at the order that
  crosses the line. Orders rejected by the API release their reservation.
- The running total is seeded from today's ``FILL`` account activities
  (what actually moved money), date-filtered to today, paginated, with
  option fills valued at the contract multiplier. Failures degrade to the
  process-local total and are retried on a later check (not silently
  marked successful).

Honest trust-boundary statement (see #60 discussion): these checks run in
the same process as the agent's tools. They raise the cost of an unwanted
order but are not a security boundary against the host itself. Cross-account
and cross-day controls belong at a proxy/gateway layer. Concurrency is
serialized with a lock; unknown-value orders are VETOED when any cap is
set (fail-closed: a $200k daily cap cannot be bypassed with market orders).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

DEFAULT_OPTION_MULTIPLIER = 100.0
_OCC_OPTION_RE = re.compile(r"^[A-Z]+\d{6}[CP]\d{8}$")
_MAX_SEED_PAGES = 50

logger = logging.getLogger(__name__)


def _error(message: str, **extra: object) -> dict:
    err: dict = {"message": message}
    err.update(extra)
    return {"error": err}


def _env_float(name: str) -> Optional[float]:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        v = float(raw)
        return v if v > 0 else None
    except ValueError:
        return None


def _is_option_symbol(symbol: object) -> bool:
    return bool(isinstance(symbol, str) and _OCC_OPTION_RE.match(symbol))


class RiskGovernor:
    """Process-local pre-trade policy checks. Inert unless limits are set."""

    def __init__(self) -> None:
        self.max_order_notional = _env_float("ALPACA_MAX_ORDER_NOTIONAL")
        self.max_daily_turnover = _env_float("ALPACA_MAX_DAILY_TURNOVER")
        self.option_multiplier = _env_float("ALPACA_OPTION_MULTIPLIER") or DEFAULT_OPTION_MULTIPLIER
        self._lock = asyncio.Lock()
        self._state_date: Optional[str] = None
        self._state_used: float = 0.0
        self._seeded = False
        self._seed_failed_date: Optional[str] = None  # today when seed last failed

    @property
    def enabled(self) -> bool:
        return self.max_order_notional is not None or self.max_daily_turnover is not None

    # ------------------------------------------------------------------
    # worst-plausible-fill valuation
    # ------------------------------------------------------------------
    def _worst_fill_value(self, body: dict) -> Optional[float]:
        """Value an order at its worst plausible fill price.

        - Single-leg options: qty (contracts) * price * multiplier.
        - Multi-leg options: parent net debit/credit ``limit_price`` *
          parent qty * multiplier (legs have no own limit field); market
          multi-leg without a parent limit is unknown.
        - Stocks/crypto: notional, or qty * worst bound price.
        - Market orders without a price reference return None (unknown).
        """
        is_option = _is_option_symbol(body.get("symbol")) or bool(body.get("legs"))
        multiplier = self.option_multiplier if is_option else 1.0

        notional = body.get("notional")
        if notional is not None:
            try:
                return float(notional) * multiplier
            except ValueError:
                return None

        qty_raw = body.get("qty")
        if qty_raw is None:
            return None
        try:
            qty = float(qty_raw)
        except ValueError:
            return None

        legs = body.get("legs")
        if legs:
            # multi-leg: parent limit_price is the net debit/credit
            lp = body.get("limit_price")
            if lp is None:
                return None
            try:
                return abs(float(lp)) * qty * multiplier
            except ValueError:
                return None

        price = self._worst_price(body)
        if price is None:
            return None
        return qty * price * multiplier

    def _worst_price(self, body: dict) -> Optional[float]:
        """Worst plausible unit price from the order's own price fields.

        - limit: the limit price is the bound.
        - stop / stop_limit: the trigger (stop) price, or the limit side of
          a stop_limit — take the more expensive side for buys, cheaper for
          sells (worst fill for the party).
        - market / trailing: no reliable bound -> None (unknown).
        """
        otype = (body.get("type") or "market").lower()
        side = (body.get("side") or "buy").lower()

        def _f(x: object) -> Optional[float]:
            try:
                return float(x) if x is not None else None
            except ValueError:
                return None

        limit_price = _f(body.get("limit_price"))
        stop_price = _f(body.get("stop_price"))

        if otype == "limit":
            return limit_price
        if otype == "stop":
            return stop_price
        if otype == "stop_limit":
            candidates = [c for c in (limit_price, stop_price) if c is not None]
            if not candidates:
                return None
            return max(candidates) if side == "buy" else min(candidates)
        return None  # market / trailing_stop: unknown without market data

    # ------------------------------------------------------------------
    # running total (seeded from today's FILL activities)
    # ------------------------------------------------------------------
    _TZ = ZoneInfo("America/New_York")

    def _today(self) -> str:
        # Alpaca dates account activities by the US trading day (Eastern
        # time).  A UTC boundary reset the running total at 19:00 New York
        # time, partway through the extended-hours session (review point).
        return datetime.now(self._TZ).strftime("%Y-%m-%d")

    async def _seed_from_activities(self, client: httpx.AsyncClient) -> bool:
        """Seed today's running total from today's FILL activities.

        Paginates via page_token (bounded), date-filtered to today, option
        fills valued at the contract multiplier. Returns True only when the
        seed actually succeeded; failures keep ``_seeded`` False and are
        retried on a later check.
        """
        if self._seeded and self._state_date == self._today():
            return True
        used = 0.0
        token: Optional[str] = None
        try:
            for _ in range(_MAX_SEED_PAGES):
                params: dict = {"page_size": 100, "date": self._today()}
                if token:
                    params["page_token"] = token
                resp = await client.get("/v2/account/activities/FILL", params=params)
                if resp.is_error:
                    raise RuntimeError("activities unavailable")
                fills = resp.json()
                if not isinstance(fills, list):
                    raise RuntimeError("unexpected activities payload")
                for act in fills:
                    price = float(act.get("price") or 0)
                    qty = abs(float(act.get("qty") or 0))
                    mult = self.option_multiplier if _is_option_symbol(act.get("symbol")) else 1.0
                    used += price * qty * mult
                if len(fills) < 100:
                    token = None
                else:
                    # The activities endpoint pages by passing the last
                    # activity's id as ``page_token``; some deployments also
                    # expose an x-next-page-token header — prefer it, fall
                    # back to the last id so a seed with >100 fills is not
                    # silently truncated to the first page (review point).
                    token = (resp.headers or {}).get("x-next-page-token")
                    last_id = fills[-1].get("id") if isinstance(fills[-1], dict) else None
                    if not token and last_id is not None:
                        token = str(last_id)
                if not token:
                    break
            self._state_date = self._today()
            self._state_used = used
            self._seeded = True
            self._seed_failed_date = None
            return True
        except Exception:
            # degrade: retry on a later check; keep local total for today
            if self._state_date != self._today():
                self._state_date = self._today()
                self._state_used = 0.0
            self._seed_failed_date = self._today()
            return False

    def release(self, value: float) -> None:
        """Release a reservation when the API rejects the order."""
        if value and value > 0:
            self._state_used = max(0.0, self._state_used - value)

    # ------------------------------------------------------------------
    # main check
    # ------------------------------------------------------------------
    async def check(
        self,
        client: httpx.AsyncClient,
        body: dict,
    ) -> tuple[Optional[dict], Optional[float]]:
        """Run policy checks. Returns (veto_or_None, reserved_value_or_None)."""
        if not self.enabled:
            return None, None

        async with self._lock:
            value = self._worst_fill_value(body)
            if value is None:
                # Fail-closed: an order whose value cannot be bounded (e.g. a
                # plain market order) could exceed both caps without
                # consuming any quota.  Refuse it rather than wave it through
                # (review point: "$200k daily cap bypassed with market
                # orders").
                return _error(
                    "VETOED: pre-trade policy — order value cannot be bounded "
                    "(market order without limit/stop/notional); use a limit "
                    "order or set notional so the caps can be applied",
                    vetoed=True,
                    reason_code="UNKNOWN_ORDER_VALUE",
                ), None

            # per-order cap
            if self.max_order_notional is not None and value is not None:
                if value > self.max_order_notional:
                    return _error(
                        "VETOED: pre-trade policy — order value exceeds per-order cap",
                        vetoed=True,
                        reason_code="MAX_ORDER_NOTIONAL",
                        order_value=round(value, 2),
                        limit=self.max_order_notional,
                    ), None

            # daily turnover (running total)
            if self.max_daily_turnover is not None:
                seeded = await self._seed_from_activities(client)
                if value is not None:
                    projected = self._state_used + value
                    if projected > self.max_daily_turnover:
                        return _error(
                            "VETOED: pre-trade policy — projected daily turnover exceeds cap",
                            vetoed=True,
                            reason_code="MAX_DAILY_TURNOVER",
                            running_total=round(self._state_used, 2),
                            order_value=round(value, 2),
                            projected=round(projected, 2),
                            limit=self.max_daily_turnover,
                            seeded=seeded,
                        ), None
                    # reserve against the running total
                    self._state_used = projected

            return None, value
