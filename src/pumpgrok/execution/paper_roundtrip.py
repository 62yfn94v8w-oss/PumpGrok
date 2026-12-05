"""One paper round trip: quote, simulate, place. Never a second send.

SNIPER buys and EXIT sells go through ``exec.quote``, then ``exec.simulate``,
then ``exec.place``, once. A timed-out or unknown place is reported as
``UNKNOWN RESULT - reconcile by signature`` and is not retried. The path
refuses a budget whose ``max_trade_fraction`` exceeds ``max_token_fraction``.
The open-position cap is ``budget.max_open_positions``. Live mode is not a
caller of this module.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol, cast

from pumpgrok.core.approval_gate import ApprovalError, active_approval
from pumpgrok.core.ids import Clock, CorrelationId, bind_correlation
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.engine.exits import exit_signal
from pumpgrok.engine.models import PRICE_SCALE, ExitPosition
from pumpgrok.execution.curve_math import spot
from pumpgrok.execution.deposits import position_deposits_by_seq
from pumpgrok.ledger.reducer import initial_state, reduce
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc, parse_ts_utc
from pumpgrok.tools.exec.place import PlaceIn
from pumpgrok.tools.exec.quote import QuoteIn
from pumpgrok.tools.exec.simulate import SimulateIn

logger = logging.getLogger(__name__)

#: Wrapped SOL mint. Quote input only; the fill is the curve, not this label.
WSOL_MINT = "So11111111111111111111111111111111111111112"
UNKNOWN_RESULT = "UNKNOWN RESULT - reconcile by signature"
TAKE_PROFIT_PARTIAL_NUM = 1
TAKE_PROFIT_PARTIAL_DEN = 2
_VIRTUAL_STEP_S = 0.05
_VIRTUAL_MAX_STEPS = 2000

ToolFn = Callable[[Any], Awaitable[Any]]


class PaperPathError(RuntimeError):
    """The paper path refused before a send, or the send's outcome is unknown."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CurveReader(Protocol):
    """Async curve read at the injected clock (``FixtureCurveSource.curve``)."""

    async def curve(self, mint: str) -> Any: ...


@dataclass(frozen=True)
class ExitPlan:
    """The rule that fired and the exact token units the sell must use."""

    ticket_id: str
    mint: str
    reason: str
    token_units: int


def assert_paper_budget(budget: RiskBudget) -> None:
    """Refuse a budget that can size one trade above its token cap."""
    if budget.max_trade_fraction > budget.max_token_fraction:
        raise PaperPathError("risk_limits", "max_trade_fraction exceeds max_token_fraction")


def sell_units(open_units: int, reason: str) -> int:
    """Full size for stop and trailing; half, rounded down, for take profit."""
    if open_units <= 0:
        raise PaperPathError("no_position", "no units to sell")
    if reason != "take_profit":
        return open_units
    partial = open_units * TAKE_PROFIT_PARTIAL_NUM // TAKE_PROFIT_PARTIAL_DEN
    if partial <= 0:
        raise PaperPathError("partial_too_small", "take profit needs at least 2 token units")
    return partial


def position_cap(budget: RiskBudget) -> int:
    """How many open positions this budget allows. The number comes from config."""
    return int(budget.max_open_positions)


def open_position_count(store: LedgerStore, clock: Clock, budget: RiskBudget) -> int:
    state = _fold(store, clock, budget)
    return sum(1 for pos in state.positions.values() if pos.token_units > 0)


async def place_approved_buy(
    *,
    quote_tool: ToolFn,
    simulate_tool: ToolFn,
    place_tool: ToolFn,
    store: LedgerStore,
    budget: RiskBudget,
    clock: Clock,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    """Quote, simulate, then place one buy. ``place_tool`` is called at most once."""
    assert_paper_budget(budget)
    if open_position_count(store, clock, budget) >= position_cap(budget):
        raise PaperPathError("max_open_positions", "open positions are at the cap")
    approval = active_approval(
        store,
        ticket_id=ticket_id,
        kind="human_buy",
        mint=_mint_of(store, ticket_id, "human_buy"),
        now_epoch=clock.now(),
    )
    if approval.size_lamports is None or approval.max_slippage_bps is None:
        raise PaperPathError("approval_mismatch", "buy approval is missing size or slippage")
    if _order_exists(store, ticket_id, "buy"):
        raise PaperPathError("already_placed", "this ticket already has a buy")
    mint = str(approval.mint)
    with bind_correlation(CorrelationId(correlation_id)):
        return await _buy_once(
            quote_tool,
            simulate_tool,
            place_tool,
            store,
            clock,
            ticket_id=ticket_id,
            mint=mint,
            approval=approval,
            decision_id=decision_id,
            correlation_id=correlation_id,
        )


async def _buy_once(
    quote_tool: ToolFn,
    simulate_tool: ToolFn,
    place_tool: ToolFn,
    store: LedgerStore,
    clock: Clock,
    *,
    ticket_id: str,
    mint: str,
    approval: Any,
    decision_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    quoted = await _step(
        clock,
        quote_tool,
        QuoteIn(
            input_mint=WSOL_MINT,
            output_mint=mint,
            amount=approval.size_lamports,
            slippage_bps=approval.max_slippage_bps,
            correlation_id=correlation_id,
        ),
    )
    if quoted is None or int(quoted.get("out_amount", 0)) <= 0:
        return _stopped(ticket_id, "buy", "quote_failed", "quote did not return a size")
    simulated = await _step(
        clock,
        simulate_tool,
        SimulateIn(
            ticket_id=ticket_id,
            mint=mint,
            side="buy",
            size_lamports=approval.size_lamports,
            slippage_bps=approval.max_slippage_bps,
            quote_id=str(quoted.get("quote_id") or "") or None,
            correlation_id=correlation_id,
        ),
    )
    if simulated is None or not simulated.get("would_fill"):
        reason = (
            "simulate_rejected"
            if simulated is None
            else str(simulated.get("rejection_reason") or "simulate_rejected")
        )
        return _stopped(ticket_id, "buy", reason, "simulate refused the buy")
    placed = await _once(
        clock,
        place_tool,
        PlaceIn(
            ticket_id=ticket_id,
            mint=mint,
            side="buy",
            decision_id=decision_id,
            size_lamports=approval.size_lamports,
            max_slippage_bps=approval.max_slippage_bps,
            approval_id=approval.id,
            quote_id=str(quoted.get("quote_id") or "") or None,
            correlation_id=correlation_id,
        ),
    )
    return _finish(
        store,
        clock,
        ticket_id=ticket_id,
        side="buy",
        seat="bot-04-sniper",
        decision_id=decision_id,
        correlation_id=correlation_id,
        placed=placed,
    )


async def plan_exit(
    *,
    store: LedgerStore,
    curves: CurveReader,
    clock: Clock,
    budget: RiskBudget,
    exits: Any,
    ticket_id: str,
    peak_scaled: int | None = None,
) -> ExitPlan | None:
    """The fired rule for one open ticket, or None when the position should be held.

    Take profit names half the open units. Stop loss and trailing stop name
    all of them. This reads the curve and writes nothing.
    """
    state = _fold(store, clock, budget)
    held = next(
        (
            pos
            for pos in state.positions.values()
            if pos.ticket_id == ticket_id and pos.token_units > 0
        ),
        None,
    )
    if held is None:
        return None
    snapshot = await curves.curve(held.mint)
    if snapshot is None or int(snapshot.t_units) <= 0:
        return None
    price = _scaled(spot(int(snapshot.s_lamports), int(snapshot.t_units)))
    entry = _scaled(held.price_entry)
    peak = _scaled(held.price_peak) if peak_scaled is None else peak_scaled
    opened = parse_ts_utc(held.opened_ts_utc) if held.opened_ts_utc else None
    signal = exit_signal(
        ExitPosition(
            mint=held.mint,
            entry_price=entry,
            peak_price=max(peak, entry),
            token_amount=int(held.token_units),
            opened_at=opened,
        ),
        price,
        exits,
        clock.now(),
    )
    if signal is None:
        return None
    return ExitPlan(
        ticket_id=ticket_id,
        mint=held.mint,
        reason=signal.reason,
        token_units=sell_units(int(held.token_units), signal.reason),
    )


async def place_rule_sell(
    *,
    quote_tool: ToolFn,
    simulate_tool: ToolFn,
    place_tool: ToolFn,
    store: LedgerStore,
    curves: CurveReader,
    clock: Clock,
    budget: RiskBudget,
    exits: Any,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
    peak_scaled: int | None = None,
) -> dict[str, Any]:
    """Place one rule sell when a human_sell approval matches the planned units."""
    assert_paper_budget(budget)
    plan = await plan_exit(
        store=store,
        curves=curves,
        clock=clock,
        budget=budget,
        exits=exits,
        ticket_id=ticket_id,
        peak_scaled=peak_scaled,
    )
    if plan is None:
        return {
            "ok": True,
            "status": "hold",
            "ticket_id": ticket_id,
            "side": "sell",
            "report": None,
        }
    if _order_exists(store, ticket_id, "sell"):
        raise PaperPathError("already_placed", "this ticket already has a sell")
    approval = active_approval(
        store,
        ticket_id=ticket_id,
        kind="human_sell",
        mint=plan.mint,
        now_epoch=clock.now(),
    )
    if approval.token_units != plan.token_units or approval.max_slippage_bps is None:
        raise PaperPathError(
            "approval_mismatch", "human_sell does not match the exit size and slippage"
        )
    if plan.reason not in ("stop_loss", "take_profit", "trailing_stop", "max_hold"):
        raise PaperPathError("exit_rule", f"unknown exit rule {plan.reason}")
    with bind_correlation(CorrelationId(correlation_id)):
        return await _sell_once(
            quote_tool=quote_tool,
            simulate_tool=simulate_tool,
            place_tool=place_tool,
            store=store,
            clock=clock,
            budget=budget,
            plan=plan,
            approval=approval,
            decision_id=decision_id,
            correlation_id=correlation_id,
        )


async def _sell_once(
    *,
    quote_tool: ToolFn,
    simulate_tool: ToolFn,
    place_tool: ToolFn,
    store: LedgerStore,
    clock: Clock,
    budget: RiskBudget,
    plan: ExitPlan,
    approval: Any,
    decision_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    quoted = await _step(
        clock,
        quote_tool,
        QuoteIn(
            input_mint=WSOL_MINT,
            output_mint=plan.mint,
            amount=_quote_lamports(store, clock, budget, plan.mint),
            slippage_bps=approval.max_slippage_bps,
            correlation_id=correlation_id,
        ),
    )
    if quoted is None or int(quoted.get("out_amount", 0)) <= 0:
        return _stopped(plan.ticket_id, "sell", "quote_failed", "quote did not return a size")
    simulated = await _step(
        clock,
        simulate_tool,
        SimulateIn(
            ticket_id=plan.ticket_id,
            mint=plan.mint,
            side="sell",
            token_units=plan.token_units,
            slippage_bps=approval.max_slippage_bps,
            quote_id=str(quoted.get("quote_id") or "") or None,
            correlation_id=correlation_id,
        ),
    )
    if simulated is None or not simulated.get("would_fill"):
        return _stopped(plan.ticket_id, "sell", "simulate_rejected", "simulate refused the sell")
    exit_reason = cast(
        Literal["stop_loss", "take_profit", "trailing_stop", "max_hold"], plan.reason
    )
    placed = await _once(
        clock,
        place_tool,
        PlaceIn(
            ticket_id=plan.ticket_id,
            mint=plan.mint,
            side="sell",
            decision_id=decision_id,
            token_units=plan.token_units,
            max_slippage_bps=approval.max_slippage_bps,
            approval_id=approval.id,
            quote_id=str(quoted.get("quote_id") or "") or None,
            exit_reason=exit_reason,
            correlation_id=correlation_id,
        ),
    )
    result = _finish(
        store,
        clock,
        ticket_id=plan.ticket_id,
        side="sell",
        seat="bot-06-exit",
        decision_id=decision_id,
        correlation_id=correlation_id,
        placed=placed,
    )
    result["rule"] = plan.reason
    result["token_units"] = plan.token_units
    return result


def _quote_lamports(store: LedgerStore, clock: Clock, budget: RiskBudget, mint: str) -> int:
    state = _fold(store, clock, budget)
    pos = state.positions.get(mint)
    basis = int(pos.cost_basis_lamports) if pos is not None else 0
    return basis if basis > 0 else 1


def _mint_of(store: LedgerStore, ticket_id: str, kind: str) -> str:
    for record in _records(store, ticket_id, kind):
        if record:
            return record
    raise ApprovalError("approval_missing", "no approval mint for this ticket")


def _records(store: LedgerStore, ticket_id: str, kind: str) -> list[str]:
    found: list[str] = []
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("ticket_id") == ticket_id
            and payload.get("kind") == kind
            and not payload.get("consumed")
        ):
            found.append(str(payload.get("mint") or ""))
    return found


def _order_exists(store: LedgerStore, ticket_id: str, side: str) -> bool:
    for event in store.read(types=["OrderPlaced"], limit=None):
        payload = event.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("ticket_id") == ticket_id
            and payload.get("side") == side
        ):
            return True
    return False


def ledger_state(store: LedgerStore, clock: Clock, budget: RiskBudget) -> Any:
    """Fold the ledger at ``clock`` with this budget's paper equity."""
    return _fold(store, clock, budget)


def _fold(store: LedgerStore, clock: Clock, budget: RiskBudget) -> Any:
    meta = store.get_meta("initial_equity_lamports")
    initial = int(meta) if meta is not None else budget.paper_equity_lamports
    state = initial_state(
        source="paper",
        initial_equity_lamports=initial,
        day_utc=format_ts_utc(clock.now())[:10],
    )
    deposits = position_deposits_by_seq(store)
    for event in store.read(limit=None):
        state = reduce(state, event, deposits=deposits)
    return state


def _scaled(lamports_per_token: Decimal) -> int:
    return int((lamports_per_token * PRICE_SCALE).to_integral_value(rounding=ROUND_HALF_UP))


async def _step(clock: Clock, tool: ToolFn, payload: Any) -> dict[str, Any] | None:
    """Run one read tool. A failure here is not a send."""
    try:
        return _dump(await _settle(clock, tool(payload)))
    except Exception as exc:
        logger.warning("paper read step failed error=%s", type(exc).__name__)
        return None


async def _once(clock: Clock, tool: ToolFn, payload: Any) -> dict[str, Any]:
    """Call the place tool one time. Any failure is an unknown send, not a retry."""
    try:
        return _dump(await _settle(clock, tool(payload)))
    except Exception as exc:
        logger.warning("paper place failed error=%s", type(exc).__name__)
        return {"status": "unknown", "reason": UNKNOWN_RESULT}


async def _settle(clock: Clock, awaitable: Awaitable[Any]) -> Any:
    if not isinstance(clock, FixtureClock):
        return await awaitable
    task: asyncio.Task[Any] = asyncio.create_task(cast(Coroutine[Any, Any, Any], awaitable))
    await clock.yield_to_loop()
    steps = 0
    while not task.done():
        if steps >= _VIRTUAL_MAX_STEPS:
            task.cancel()
            await clock.yield_to_loop()
            raise PaperPathError("unknown", UNKNOWN_RESULT)
        clock.advance_to(clock.now() + _VIRTUAL_STEP_S)
        steps += 1
        await clock.yield_to_loop()
    return task.result()


def _dump(out: Any) -> dict[str, Any]:
    if isinstance(out, dict):
        return out
    dumped: dict[str, Any] = out.model_dump(mode="json")
    return dumped


def _stopped(ticket_id: str, side: str, code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "rejected",
        "ticket_id": ticket_id,
        "side": side,
        "code": code,
        "report": message,
    }


def _finish(
    store: LedgerStore,
    clock: Clock,
    *,
    ticket_id: str,
    side: str,
    seat: str,
    decision_id: str,
    correlation_id: str,
    placed: dict[str, Any],
) -> dict[str, Any]:
    status = str(placed.get("status") or "unknown")
    unknown = status == "unknown"
    report = UNKNOWN_RESULT if unknown else None
    text = (
        f"{report} ticket={ticket_id}"
        if unknown
        else f"paper {side} status={status} ticket={ticket_id}"
    )
    store.append(
        ts_utc=format_ts_utc(clock.now()),
        source="paper",
        correlation_id=correlation_id,
        idempotency_key=f"journal|{side}|{ticket_id}|{decision_id}",
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": seat,
            "note_kind": "note",
            "text": text,
            "refs": [ticket_id],
        },
    )
    return {
        "ok": status in ("filled", "partial"),
        "status": status,
        "ticket_id": ticket_id,
        "side": side,
        "report": report,
        "reason": placed.get("reason"),
    }
