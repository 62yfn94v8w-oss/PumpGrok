"""Paper fills priced from a live quote. No transaction is built or sent.

Buys and sells are one ledger batch each. A missing or stale quote writes no
order. Auto mode, when the operator has opted in and the engagement is paper,
turns one fresh RISK CLEAR into one system approval and one buy. KILL and
CONDITIONAL do not. Exit rules use the configured ``exits`` section.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any

from pumpgrok.config.sections.paper import paper_auto_refusal
from pumpgrok.config.settings import Settings
from pumpgrok.core.approval_gate import (
    RISK_CLEAR_FRESHNESS_S,
    VERDICT_WORDS,
    ApprovalError,
    require_ticket_mint,
    risk_verdict_text,
)
from pumpgrok.core.approvals import ApprovalRecord
from pumpgrok.core.idempotency import canonical_json, exec_place_key
from pumpgrok.core.ids import mint_approval_id
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.engine.exits import exit_signal
from pumpgrok.engine.models import PRICE_SCALE, ExitPosition
from pumpgrok.execution.market_quotes import (
    MarketMark,
    MarketQuoteBook,
    MarketQuoteError,
    enforce_buy,
    enforce_mark,
    enforce_sell,
)
from pumpgrok.execution.paper_roundtrip import (
    PaperPathError,
    assert_paper_budget,
    ledger_state,
    position_cap,
    sell_units,
)
from pumpgrok.ledger.equity import equity_mismatch
from pumpgrok.ledger.reducer import position_value_lamports
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import Clock, format_ts_utc, parse_ts_utc

_SNIPER = "bot-04-sniper"
_EXIT = "bot-06-exit"
_RISK = "bot-02-risk"
_AUTO = "auto/paper"


def auto_size_lamports(budget: RiskBudget, equity_lamports: int) -> int:
    """Lamports at ``max_trade_fraction`` of the ledger equity, capped by the token fraction.

    ``equity_lamports`` is the ledger genesis. Config supplies the fractions.
    Drawdown and the daily-loss halt fold the same genesis.
    """
    assert_paper_budget(budget)
    if equity_lamports <= 0:
        raise PaperPathError("equity_mismatch", "ledger paper equity is missing")
    equity = Decimal(equity_lamports)
    trade = int((equity * budget.max_trade_fraction).to_integral_value(rounding=ROUND_DOWN))
    token = int((equity * budget.max_token_fraction).to_integral_value(rounding=ROUND_DOWN))
    size = min(trade, token)
    if size <= 0:
        raise PaperPathError("size_too_small", "configured trade size is zero")
    return size


def require_matching_equity(store: LedgerStore, budget: RiskBudget) -> int:
    """Ledger genesis. Refuse when it disagrees with config ``paper_equity_sol``.

    No genesis row yet is not a mismatch: the first write stamps the configured
    equity. After that the row is the one base and is never overwritten.
    """
    raw = store.get_meta("initial_equity_lamports")
    genesis = int(raw) if raw is not None else None
    conflict = equity_mismatch(budget, genesis)
    if conflict is not None:
        raise PaperPathError("equity_mismatch", conflict)
    if genesis is None:
        return budget.paper_equity_lamports
    return genesis


def require_auto_paper(settings: Settings) -> None:
    """Refuse auto mode unless it is opted in and both mode and engagement are paper."""
    refusal = paper_auto_refusal(
        settings.effective_mode, settings.paper.engagement, settings.paper.auto_approve
    )
    if refusal is not None:
        raise PaperPathError("live_refused", refusal)
    if not settings.paper.auto_approve:
        raise PaperPathError("auto_off", "paper.auto_approve is false")


def record_risk_verdict(
    store: LedgerStore,
    *,
    ticket_id: str,
    mint: str,
    verdict: str,
    clock: Clock,
    correlation_id: str = "desk",
) -> dict[str, Any]:
    """Append one RISK verdict. The seat is risk. CLEAR is the auto-paper word."""
    if verdict not in VERDICT_WORDS:
        raise PaperPathError("verdict", "verdict must be CLEAR, CONDITIONAL, KILL or BLIND")
    require_ticket_mint(store, ticket_id, mint)
    text = risk_verdict_text(verdict, mint, ticket_id)
    now = clock.now()
    _note(
        store,
        ts_utc=format_ts_utc(now),
        correlation_id=correlation_id,
        idempotency_key=f"verdict|{ticket_id}|{verdict}|{int(now * 1000)}",
        seat=_RISK,
        note_kind="verdict",
        text=text,
        refs=[ticket_id],
    )
    return {"ok": True, "ticket_id": ticket_id, "mint": mint, "verdict": verdict, "text": text}


async def run_auto_entry(
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
    seat: str = _SNIPER,
) -> dict[str, Any]:
    """One fresh approval and one paper buy after the latest CLEAR.

    Every attempt mints a new approval at the current ledger size and voids
    older unconsumed auto buys for this ticket. ``seat`` is the caller. The
    approval's ``approved_by`` stays ``risk_engine``: RISK's CLEAR authorises it.
    """
    require_auto_paper(settings)
    assert_paper_budget(settings.risk)
    equity = require_matching_equity(store, settings.risk)
    _guard_entry(ledger_state(store, clock, settings.risk), settings.risk)
    if _order_exists(store, ticket_id, "buy"):
        raise PaperPathError("already_placed", "this ticket already has a buy")
    mint = _ticket_mint(store, ticket_id)
    verdict = latest_verdict(store, ticket_id, mint)
    if verdict is None:
        _refuse_note(
            store, clock, ticket_id, correlation_id, "no RISK verdict for this ticket", seat=seat
        )
        raise PaperPathError("risk_clear_missing", "no RISK verdict for this ticket")
    word, cleared = verdict
    if word != "CLEAR":
        _refuse_note(
            store,
            clock,
            ticket_id,
            correlation_id,
            f"RISK verdict={word} does not auto-place",
            seat=seat,
        )
        raise PaperPathError("verdict", f"RISK {word} does not auto-place")
    age = clock.now() - cleared
    if age < 0 or age > RISK_CLEAR_FRESHNESS_S:
        _refuse_note(
            store, clock, ticket_id, correlation_id, "RISK CLEAR is outside 300s", seat=seat
        )
        raise PaperPathError("approval_expired", "RISK CLEAR is outside the 300s freshness window")
    size = auto_size_lamports(settings.risk, equity)
    _supersede_auto(store, clock, ticket_id, "buy", seat=seat, correlation_id=correlation_id)
    approval = _record_auto_buy(
        store,
        clock,
        ticket_id=ticket_id,
        mint=mint,
        size_lamports=size,
        slippage_bps=settings.paper.max_slippage_bps,
        correlation_id=correlation_id,
        seat=seat,
        clear_at=cleared,
    )
    if approval.size_lamports is None or approval.max_slippage_bps is None:
        raise PaperPathError("approval_mismatch", "auto buy approval is missing size or slippage")
    size = approval.size_lamports
    slippage = approval.max_slippage_bps
    try:
        mark = await book.buy(mint, size, slippage, clock.now())
        enforce_buy(
            mark,
            lamports=size,
            slippage_bps=slippage,
            now=clock.now(),
            liquidity_multiple=settings.risk.liquidity_floor_multiple,
        )
    except MarketQuoteError as exc:
        _refuse_note(store, clock, ticket_id, correlation_id, str(exc), seat=seat)
        raise PaperPathError(exc.code, str(exc)) from exc
    return _commit_buy(
        store,
        clock,
        settings.risk,
        approval=approval,
        mark=mark,
        ticket_id=ticket_id,
        decision_id=decision_id,
        correlation_id=correlation_id,
        auto=True,
        seat=seat,
    )


async def place_market_buy(
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
    approval: ApprovalRecord,
    decision_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    """One human-approved paper buy at the live quote. The approval is not retyped here."""
    assert_paper_budget(settings.risk)
    _guard_entry(ledger_state(store, clock, settings.risk), settings.risk)
    if approval.kind != "human_buy" or approval.size_lamports is None:
        raise PaperPathError("approval_mismatch", "buy approval is missing size or slippage")
    if approval.max_slippage_bps is None or approval.mint is None:
        raise PaperPathError("approval_mismatch", "buy approval is missing size or slippage")
    if _order_exists(store, ticket_id, "buy"):
        raise PaperPathError("already_placed", "this ticket already has a buy")
    try:
        mark = await book.buy(
            str(approval.mint), approval.size_lamports, approval.max_slippage_bps, clock.now()
        )
        enforce_buy(
            mark,
            lamports=approval.size_lamports,
            slippage_bps=approval.max_slippage_bps,
            now=clock.now(),
            liquidity_multiple=settings.risk.liquidity_floor_multiple,
        )
    except MarketQuoteError as exc:
        raise PaperPathError(exc.code, str(exc)) from exc
    return _commit_buy(
        store,
        clock,
        settings.risk,
        approval=approval,
        mark=mark,
        ticket_id=ticket_id,
        decision_id=decision_id,
        correlation_id=correlation_id,
        auto=False,
    )


async def plan_market(
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
) -> dict[str, Any] | None:
    """The fired exit rule at the live mark. Writes nothing. A stale mark refuses."""
    state = ledger_state(store, clock, settings.risk)
    held = _held(state, ticket_id)
    if held is None:
        return None
    try:
        mark = await book.mark(held.mint, clock.now())
        enforce_mark(mark, now=clock.now())
    except MarketQuoteError as exc:
        raise PaperPathError(exc.code, str(exc)) from exc
    signal = _signal(held, mark, settings, clock.now())
    if signal is None:
        return {"ok": True, "status": "hold", "ticket_id": ticket_id, "mint": held.mint}
    units = sell_units(int(held.token_units), signal.reason)
    return {
        "ok": True,
        "status": "planned",
        "ticket_id": ticket_id,
        "mint": held.mint,
        "rule": signal.reason,
        "token_units": units,
        "recorded": False,
    }


async def place_market_sell(
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
    approval: ApprovalRecord,
    decision_id: str,
    correlation_id: str,
    rule: str,
    token_units: int,
) -> dict[str, Any]:
    """One paper sell of ``token_units`` at the live quote. One send, no retry."""
    if approval.max_slippage_bps is None or approval.mint is None:
        raise PaperPathError("approval_mismatch", "sell approval is missing size or slippage")
    if approval.token_units != token_units:
        raise PaperPathError("approval_mismatch", "sell approval does not match the exit size")
    if _decision_exists(store, decision_id):
        raise PaperPathError("already_placed", "this decision was already placed")
    try:
        mark = await book.sell(
            str(approval.mint), token_units, approval.max_slippage_bps, clock.now()
        )
        enforce_sell(
            mark,
            token_units=token_units,
            slippage_bps=approval.max_slippage_bps,
            now=clock.now(),
        )
    except MarketQuoteError as exc:
        raise PaperPathError(exc.code, str(exc)) from exc
    return _commit_sell(
        store,
        clock,
        settings,
        approval=approval,
        mark=mark,
        ticket_id=ticket_id,
        decision_id=decision_id,
        correlation_id=correlation_id,
        rule=rule,
        token_units=token_units,
        auto=approval.approved_by == "risk_engine",
    )


async def monitor_once(  # noqa: PLR0911
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    """Mark one position. When auto paper is on, a fired rule sells once."""
    state = ledger_state(store, clock, settings.risk)
    held = _held(state, ticket_id)
    if held is None:
        return {
            "ok": True,
            "status": "flat",
            "ticket_id": ticket_id,
            "side": "sell",
            "report": None,
        }
    try:
        mark = await book.mark(held.mint, clock.now())
        enforce_mark(mark, now=clock.now())
    except MarketQuoteError as exc:
        _refuse_note(store, clock, ticket_id, correlation_id, str(exc))
        return {
            "ok": False,
            "status": "stale",
            "ticket_id": ticket_id,
            "side": "sell",
            "code": exc.code,
            "report": str(exc),
        }
    _write_mark(store, clock, settings.risk, held.mint, mark, correlation_id)
    state = ledger_state(store, clock, settings.risk)
    held = _held(state, ticket_id)
    if held is None:
        return {
            "ok": True,
            "status": "flat",
            "ticket_id": ticket_id,
            "side": "sell",
            "report": None,
        }
    signal = _signal(held, mark, settings, clock.now())
    if signal is None:
        return {
            "ok": True,
            "status": "hold",
            "ticket_id": ticket_id,
            "side": "sell",
            "report": None,
        }
    units = sell_units(int(held.token_units), signal.reason)
    if not _auto_on(settings):
        return {
            "ok": True,
            "status": "planned",
            "ticket_id": ticket_id,
            "mint": held.mint,
            "side": "sell",
            "rule": signal.reason,
            "token_units": units,
            "recorded": False,
            "report": None,
        }
    verdict = latest_verdict(store, ticket_id, held.mint)
    if verdict is None or verdict[0] != "CLEAR":
        word = "none" if verdict is None else verdict[0]
        _refuse_note(
            store,
            clock,
            ticket_id,
            correlation_id,
            f"RISK verdict={word} does not auto-place",
        )
        return {
            "ok": False,
            "status": "refused",
            "ticket_id": ticket_id,
            "side": "sell",
            "rule": signal.reason,
            "report": f"RISK {word} does not auto-place",
        }
    approval = _record_auto_sell(
        store,
        clock,
        ticket_id=ticket_id,
        mint=held.mint,
        token_units=units,
        slippage_bps=settings.paper.max_slippage_bps,
        rule=signal.reason,
        correlation_id=correlation_id,
    )
    try:
        sold = await book.sell(held.mint, units, settings.paper.max_slippage_bps, clock.now())
        enforce_sell(
            sold,
            token_units=units,
            slippage_bps=settings.paper.max_slippage_bps,
            now=clock.now(),
        )
    except MarketQuoteError as exc:
        _refuse_note(store, clock, ticket_id, correlation_id, str(exc))
        return {
            "ok": False,
            "status": "rejected",
            "ticket_id": ticket_id,
            "side": "sell",
            "code": exc.code,
            "rule": signal.reason,
            "report": str(exc),
        }
    result = _commit_sell(
        store,
        clock,
        settings,
        approval=approval,
        mark=sold,
        ticket_id=ticket_id,
        decision_id=decision_id,
        correlation_id=correlation_id,
        rule=signal.reason,
        token_units=units,
        auto=True,
    )
    return result


async def monitor_loop(
    *,
    book: MarketQuoteBook,
    store: LedgerStore,
    settings: Settings,
    clock: Clock,
    ticket_id: str,
    new_decision_id: Callable[[], str],
    correlation_id: str,
    once: bool,
) -> dict[str, Any]:
    """Poll at ``exits.stop_loss_poll_seconds`` until the position is flat or ``once``.

    Each poll gets its own decision id, so a later rule can sell the units a
    partial take-profit left open. A poll that does not send does not retry.
    """
    while True:
        result = await monitor_once(
            book=book,
            store=store,
            settings=settings,
            clock=clock,
            ticket_id=ticket_id,
            decision_id=str(new_decision_id()),
            correlation_id=correlation_id,
        )
        if once or result.get("status") in ("flat", "filled"):
            return result
        await clock.sleep(float(settings.exits.stop_loss_poll_seconds))


def latest_verdict(store: LedgerStore, ticket_id: str, mint: str) -> tuple[str, float] | None:
    """The newest RISK verdict line for this ticket and mint, if the text matches exactly."""
    found: tuple[str, float] | None = None
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "verdict":
            continue
        text = str(payload.get("text", ""))
        word = next(
            (item for item in VERDICT_WORDS if text == risk_verdict_text(item, mint, ticket_id)),
            None,
        )
        if word is None:
            continue
        stamped = parse_ts_utc(str(event["ts_utc"]))
        if found is None or stamped >= found[1]:
            found = (word, stamped)
    return found


def _auto_on(settings: Settings) -> bool:
    if not settings.paper.auto_approve:
        return False
    return paper_auto_refusal(settings.effective_mode, settings.paper.engagement, True) is None


def _commit_buy(
    store: LedgerStore,
    clock: Clock,
    budget: RiskBudget,
    *,
    approval: ApprovalRecord,
    mark: MarketMark,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
    auto: bool,
    seat: str = _SNIPER,
) -> dict[str, Any]:
    state = ledger_state(store, clock, budget)
    _guard_entry(state, budget)
    if str(approval.mint) != mark.mint:
        raise PaperPathError("approval_mismatch", "quote mint does not match the approval")
    if approval.size_lamports is not None and approval.size_lamports != mark.in_amount:
        raise PaperPathError("approval_mismatch", "quote size does not match the approval")
    price = Decimal(mark.in_amount) / Decimal(mark.out_amount)
    now = format_ts_utc(clock.now())
    order_id = decision_id
    prefix = _AUTO if auto else "paper"
    text = (
        f"{prefix} buy status=filled ticket={ticket_id} mint={mark.mint} "
        f"size_lamports={mark.in_amount} out_units={mark.out_amount} "
        f"slippage_bps={approval.max_slippage_bps} source=quote"
    )
    rows = [
        _consume_row(now, correlation_id, approval),
        _order_row(
            now,
            correlation_id,
            order_id=order_id,
            decision_id=decision_id,
            ticket_id=ticket_id,
            mint=mark.mint,
            side="buy",
            slippage_bps=int(approval.max_slippage_bps or 0),
            size_lamports=mark.in_amount,
            token_units=0,
            mark=mark,
            approval=approval,
            seat=seat,
        ),
        _fill_row(
            now,
            correlation_id,
            order_id=order_id,
            decision_id=decision_id,
            mint=mark.mint,
            side="buy",
            filled_lamports=mark.in_amount,
            filled_units=mark.out_amount,
            price=price,
            cash_delta=-mark.in_amount,
            mark=mark,
        ),
        {
            "ts_utc": now,
            "source": "paper",
            "correlation_id": correlation_id,
            "idempotency_key": f"position|{order_id}",
            "type": "PositionOpened",
            "payload": {
                "source": "paper",
                "mint": mark.mint,
                "price_entry": str(price),
                "token_units": mark.out_amount,
                "cost_basis_lamports": mark.in_amount,
                "opened_ts_utc": now,
                "symbol": "",
                "creator": "",
                "ticket_id": ticket_id,
                "score": "0",
            },
        },
        _note_row(
            now,
            correlation_id,
            f"journal|buy|{ticket_id}|{decision_id}",
            seat,
            text,
            ticket_id,
        ),
    ]
    _append(store, rows)
    return {
        "ok": True,
        "status": "filled",
        "ticket_id": ticket_id,
        "side": "buy",
        "report": None,
        "size_lamports": mark.in_amount,
        "out_amount": mark.out_amount,
        "auto": auto,
    }


def _commit_sell(
    store: LedgerStore,
    clock: Clock,
    settings: Settings,
    *,
    approval: ApprovalRecord,
    mark: MarketMark,
    ticket_id: str,
    decision_id: str,
    correlation_id: str,
    rule: str,
    token_units: int,
    auto: bool,
) -> dict[str, Any]:
    state = ledger_state(store, clock, settings.risk)
    held = _held(state, ticket_id)
    if held is None or int(held.token_units) < token_units:
        raise PaperPathError("no_position", "no units to sell")
    price = Decimal(mark.out_amount) / Decimal(token_units)
    now = format_ts_utc(clock.now())
    order_id = decision_id
    closes = token_units >= int(held.token_units)
    basis = int(held.cost_basis_lamports) - int(held.deposit_lamports)
    sold_basis = basis if closes else basis * token_units // int(held.token_units)
    realized = mark.out_amount - sold_basis
    prefix = _AUTO if auto else "paper"
    text = (
        f"{prefix} sell status=filled ticket={ticket_id} rule={rule} "
        f"token_units={token_units} out_lamports={mark.out_amount} source=quote"
    )
    rows: list[dict[str, Any]] = [
        _consume_row(now, correlation_id, approval),
        _order_row(
            now,
            correlation_id,
            order_id=order_id,
            decision_id=decision_id,
            ticket_id=ticket_id,
            mint=held.mint,
            side="sell",
            slippage_bps=int(approval.max_slippage_bps or 0),
            size_lamports=0,
            token_units=token_units,
            mark=mark,
            approval=approval,
            seat=_EXIT,
        ),
        _fill_row(
            now,
            correlation_id,
            order_id=order_id,
            decision_id=decision_id,
            mint=held.mint,
            side="sell",
            filled_lamports=mark.out_amount,
            filled_units=token_units,
            price=price,
            cash_delta=mark.out_amount,
            mark=mark,
        ),
    ]
    if closes:
        try:
            hold_s = int(clock.now() - parse_ts_utc(held.opened_ts_utc))
        except ValueError:
            hold_s = 0
        pnl = Decimal(realized) / Decimal(basis) if basis else Decimal(0)
        rows.append(
            {
                "ts_utc": now,
                "source": "paper",
                "correlation_id": correlation_id,
                "idempotency_key": f"close|{order_id}",
                "type": "PositionClosed",
                "payload": {
                    "source": "paper",
                    "mint": held.mint,
                    "price_exit": str(price),
                    "proceeds_lamports": mark.out_amount,
                    "realized_pnl_lamports": realized,
                    "reason": rule,
                    "pnl_pct": str(pnl),
                    "hold_seconds": max(hold_s, 0),
                    "venue_tx_ref": f"paper-quote:{mark.quote_id}",
                },
            }
        )
    rows.append(
        _note_row(
            now,
            correlation_id,
            f"journal|sell|{ticket_id}|{decision_id}",
            _EXIT,
            text,
            ticket_id,
        )
    )
    _append(store, rows)
    return {
        "ok": True,
        "status": "filled",
        "ticket_id": ticket_id,
        "side": "sell",
        "report": None,
        "rule": rule,
        "token_units": token_units,
        "out_amount": mark.out_amount,
        "auto": auto,
    }


def _guard_entry(state: Any, budget: RiskBudget) -> None:
    if state.halt.active:
        raise PaperPathError("halted", "desk is halted")
    if state.kill_switch.active:
        raise PaperPathError("kill_switch", "kill switch is active")
    if int(state.counters.trades_today) >= int(budget.max_trades_per_day):
        raise PaperPathError("max_trades_per_day", "daily trade cap is reached")
    open_count = sum(1 for pos in state.positions.values() if int(pos.token_units) > 0)
    if open_count >= position_cap(budget):
        raise PaperPathError("max_open_positions", "open positions are at the cap")
    equity = _equity(state)
    day = int(state.day_start_equity_lamports)
    peak = int(state.peak_equity_lamports)
    if day <= 0 or peak <= 0:
        raise PaperPathError("risk_limits", "equity baseline is missing")
    if Decimal(day - equity) / Decimal(day) >= budget.daily_loss_halt_fraction:
        raise PaperPathError("daily_loss_halt", "daily loss halt is reached")
    if Decimal(peak - equity) / Decimal(peak) >= budget.drawdown_halt_fraction:
        raise PaperPathError("drawdown_halt", "drawdown halt is reached")


def _equity(state: Any) -> int:
    return int(state.cash_lamports) + sum(
        position_value_lamports(pos) for pos in state.positions.values() if int(pos.token_units) > 0
    )


def _signal(held: Any, mark: MarketMark, settings: Settings, now: float) -> Any:
    entry = _scaled(Decimal(held.price_entry))
    peak = _scaled(Decimal(held.price_peak))
    price = _scaled(mark.price_lamports_per_base)
    opened = parse_ts_utc(held.opened_ts_utc) if held.opened_ts_utc else None
    return exit_signal(
        ExitPosition(
            mint=held.mint,
            entry_price=entry,
            peak_price=max(peak, entry, price),
            token_amount=int(held.token_units),
            opened_at=opened,
        ),
        price,
        settings.exits,
        now,
    )


def _scaled(lamports_per_base: Decimal) -> int:
    return int((lamports_per_base * PRICE_SCALE).to_integral_value(rounding=ROUND_HALF_UP))


def _held(state: Any, ticket_id: str) -> Any:
    return next(
        (
            pos
            for pos in state.positions.values()
            if pos.ticket_id == ticket_id and int(pos.token_units) > 0
        ),
        None,
    )


def _ticket_mint(store: LedgerStore, ticket_id: str) -> str:
    notes = []
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "ticket":
            continue
        refs = payload.get("refs")
        if isinstance(refs, list) and ticket_id in refs:
            notes.append(str(payload.get("text", "")))
    if not notes:
        raise ApprovalError("ticket_missing", f"no ticket {ticket_id}")
    tokens = notes[-1].split()
    mint = next((token for token in tokens if token not in {ticket_id} and len(token) >= 32), "")
    if not mint:
        raise ApprovalError("approval_mismatch", "ticket mint does not match the approval")
    require_ticket_mint(store, ticket_id, mint)
    return mint


def _record_auto_buy(
    store: LedgerStore,
    clock: Clock,
    *,
    ticket_id: str,
    mint: str,
    size_lamports: int,
    slippage_bps: int,
    correlation_id: str,
    seat: str,
    clear_at: float,
) -> ApprovalRecord:
    now = datetime.fromtimestamp(clock.now(), UTC)
    approval = ApprovalRecord(
        id=mint_approval_id(clock),
        kind="autonomous_paper",
        ticket_id=ticket_id,
        mint=mint,
        size_lamports=size_lamports,
        max_slippage_bps=slippage_bps,
        approved_by="risk_engine",
        raw_message=(
            f"{_AUTO} buy ticket={ticket_id} mint={mint} "
            f"size_lamports={size_lamports} slippage_bps={slippage_bps} "
            f"clear_at={format_ts_utc(clear_at)}"
        ),
        at=now,
    )
    _write_approval(store, approval, format_ts_utc(clock.now()), correlation_id, seat)
    return approval


def _record_auto_sell(
    store: LedgerStore,
    clock: Clock,
    *,
    ticket_id: str,
    mint: str,
    token_units: int,
    slippage_bps: int,
    rule: str,
    correlation_id: str,
) -> ApprovalRecord:
    now = datetime.fromtimestamp(clock.now(), UTC)
    approval = ApprovalRecord(
        id=mint_approval_id(clock),
        kind="autonomous_paper",
        ticket_id=ticket_id,
        mint=mint,
        token_units=token_units,
        max_slippage_bps=slippage_bps,
        exit_rule_id=rule,
        approved_by="risk_engine",
        raw_message=(
            f"{_AUTO} sell ticket={ticket_id} mint={mint} rule={rule} "
            f"token_units={token_units} slippage_bps={slippage_bps}"
        ),
        at=now,
    )
    _write_approval(store, approval, format_ts_utc(clock.now()), correlation_id, _EXIT)
    return approval


def _supersede_auto(
    store: LedgerStore,
    clock: Clock,
    ticket_id: str,
    side: str,
    *,
    seat: str,
    correlation_id: str,
) -> None:
    """Void unconsumed auto approvals for this ticket and side.

    The consumed row is the void. The journal note names the caller and the
    approval that a fresh attempt replaced.
    """
    needle = f"{_AUTO} {side} "
    stale = [
        record
        for record in _unconsumed_auto(store)
        if record.ticket_id == ticket_id and record.raw_message.startswith(needle)
    ]
    if not stale:
        return
    now = format_ts_utc(clock.now())
    rows: list[dict[str, Any]] = []
    for record in stale:
        rows.append(_consume_row(now, correlation_id, record))
        rows.append(
            _note_row(
                now,
                correlation_id,
                f"journal|supersede|{record.id}",
                seat,
                (
                    f"{_AUTO} superseded approval={record.id} ticket={ticket_id} "
                    f"side={side} reason=fresh attempt"
                ),
                ticket_id,
            )
        )
    _append(store, rows)


def _unconsumed_auto(store: LedgerStore) -> list[ApprovalRecord]:
    latest: dict[str, dict[str, Any]] = {}
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("id"):
            latest[str(payload["id"])] = payload
    found: list[ApprovalRecord] = []
    for approval_id, payload in latest.items():
        if payload.get("kind") != "autonomous_paper" or payload.get("consumed"):
            continue
        if not str(payload.get("raw_message", "")).startswith(_AUTO):
            continue
        try:
            found.append(
                ApprovalRecord(
                    id=approval_id,
                    kind="autonomous_paper",
                    ticket_id=payload.get("ticket_id") or None,
                    mint=payload.get("mint") or None,
                    size_lamports=payload.get("size_lamports") or None,
                    token_units=payload.get("token_units") or None,
                    max_slippage_bps=payload.get("max_slippage_bps") or None,
                    exit_rule_id=payload.get("exit_rule_id") or None,
                    approved_by="risk_engine",
                    raw_message=str(payload.get("raw_message", "")),
                    at=datetime.fromisoformat(str(payload.get("at", ""))),
                    consumed=False,
                )
            )
        except ValueError:
            continue
    return found


def _write_approval(
    store: LedgerStore,
    approval: ApprovalRecord,
    ts_utc: str,
    correlation_id: str,
    seat: str,
) -> None:
    _append(
        store,
        [
            {
                "ts_utc": ts_utc,
                "source": "paper",
                "correlation_id": correlation_id,
                "idempotency_key": f"approval|{approval.id}",
                "type": "ApprovalRecorded",
                "payload": _approval_payload(approval, consumed=False),
            },
            _note_row(
                ts_utc,
                correlation_id,
                f"journal|approval|{approval.id}",
                seat,
                approval.raw_message,
                str(approval.ticket_id or ""),
            ),
        ],
    )


def _write_mark(  # noqa: PLR0917
    store: LedgerStore,
    clock: Clock,
    budget: RiskBudget,
    mint: str,
    mark: MarketMark,
    correlation_id: str,
) -> None:
    state = ledger_state(store, clock, budget)
    held = state.positions.get(mint)
    units = int(held.token_units) if held is not None else 0
    mtm = int(
        (mark.price_lamports_per_base * Decimal(units)).to_integral_value(rounding=ROUND_DOWN)
    )
    cash = int(state.cash_lamports)
    ts = format_ts_utc(clock.now())
    prices = {
        mint: {
            "spot": str(mark.price_lamports_per_base),
            "mtm_lamports": mtm,
            "venue_fee_lamports": 0,
            "ts_utc": ts,
            "source": mark.source,
        }
    }
    store.append(
        ts_utc=ts,
        source="paper",
        correlation_id=correlation_id,
        idempotency_key=f"mtm|{mint}|{int(clock.now() * 1000)}",
        type="MarkToMarket",
        payload={
            "source": "paper",
            "ts_source": mark.source,
            "cash_lamports": cash,
            "equity_lamports": cash + mtm,
            "unrealized_lamports": mtm,
            "prices_json": json.dumps(prices),
        },
    )


def _approval_payload(approval: ApprovalRecord, *, consumed: bool) -> dict[str, Any]:
    return {
        "source": "paper",
        "id": approval.id,
        "kind": approval.kind,
        "approved_by": approval.approved_by,
        "at": approval.at.isoformat(),
        "ticket_id": approval.ticket_id or "",
        "mint": approval.mint or "",
        "size_lamports": approval.size_lamports or 0,
        "token_units": approval.token_units or 0,
        "max_slippage_bps": approval.max_slippage_bps or 0,
        "exit_rule_id": approval.exit_rule_id or "",
        "raw_message": approval.raw_message,
        "consumed": consumed,
    }


def _consume_row(ts_utc: str, correlation_id: str, approval: ApprovalRecord) -> dict[str, Any]:
    return {
        "ts_utc": ts_utc,
        "source": "paper",
        "correlation_id": correlation_id,
        "idempotency_key": f"consume|{approval.id}",
        "type": "ApprovalRecorded",
        "payload": _approval_payload(approval, consumed=True),
    }


def _order_row(
    ts_utc: str,
    correlation_id: str,
    *,
    order_id: str,
    decision_id: str,
    ticket_id: str,
    mint: str,
    side: str,
    slippage_bps: int,
    size_lamports: int,
    token_units: int,
    mark: MarketMark,
    approval: ApprovalRecord,
    seat: str,
) -> dict[str, Any]:
    return {
        "ts_utc": ts_utc,
        "source": "paper",
        "correlation_id": correlation_id,
        "idempotency_key": exec_place_key(ticket_id, side, decision_id),
        "type": "OrderPlaced",
        "payload": {
            "source": "paper",
            "order_id": order_id,
            "decision_id": decision_id,
            "ticket_id": ticket_id,
            "side": side,
            "mint": mint,
            "slippage_bps": slippage_bps,
            "size_lamports": size_lamports,
            "token_units": token_units,
            "quote_json": canonical_json(
                {
                    "source": mark.source,
                    "quote_id": mark.quote_id,
                    "in_amount": mark.in_amount,
                    "out_amount": mark.out_amount,
                    "price_impact_ratio": str(mark.price_impact_ratio),
                    "price_lamports_per_base": str(mark.price_lamports_per_base),
                }
            ),
            "approval_json": canonical_json(
                {"approval_id": approval.id, "kind": approval.kind, "by": approval.approved_by}
            ),
            "risk_json": "{}",
            "seat": seat,
        },
    }


def _fill_row(
    ts_utc: str,
    correlation_id: str,
    *,
    order_id: str,
    decision_id: str,
    mint: str,
    side: str,
    filled_lamports: int,
    filled_units: int,
    price: Decimal,
    cash_delta: int,
    mark: MarketMark,
) -> dict[str, Any]:
    mid = mark.price_lamports_per_base
    slipped = 0
    if mid > 0:
        gap = (price - mid) / mid * Decimal(10_000)
        if side == "sell":
            gap = -gap
        slipped = max(int(gap.to_integral_value(rounding=ROUND_HALF_UP)), 0)
    return {
        "ts_utc": ts_utc,
        "source": "paper",
        "correlation_id": correlation_id,
        "idempotency_key": f"fill|{order_id}",
        "type": "FillRecorded",
        "payload": {
            "source": "paper",
            "order_id": order_id,
            "decision_id": decision_id,
            "side": side,
            "mint": mint,
            "filled_lamports": filled_lamports,
            "filled_units": filled_units,
            "filled_fraction": "1",
            "price_avg": str(price),
            "venue_fee_lamports": 0,
            "network_cost_lamports": 0,
            "cash_delta_lamports": cash_delta,
            "latency_s": "0",
            "venue_tx_ref": f"paper-quote:{mark.quote_id}",
            "curve_before_s": 0,
            "curve_before_t": 0,
            "curve_after_s": 0,
            "curve_after_t": 0,
            "route": "quote",
            "realised_slippage_bps": slipped,
        },
    }


def _note_row(  # noqa: PLR0917
    ts_utc: str,
    correlation_id: str,
    idempotency_key: str,
    seat: str,
    text: str,
    ticket_id: str,
) -> dict[str, Any]:
    return {
        "ts_utc": ts_utc,
        "source": "paper",
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
        "type": "JournalNote",
        "payload": {
            "source": "paper",
            "seat": seat,
            "note_kind": "note",
            "text": text,
            "refs": [ticket_id],
        },
    }


def _note(
    store: LedgerStore,
    *,
    ts_utc: str,
    correlation_id: str,
    idempotency_key: str,
    seat: str,
    note_kind: str,
    text: str,
    refs: list[str],
) -> None:
    store.append(
        ts_utc=ts_utc,
        source="paper",
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": seat,
            "note_kind": note_kind,
            "text": text,
            "refs": refs,
        },
    )


def _refuse_note(
    store: LedgerStore,
    clock: Clock,
    ticket_id: str,
    correlation_id: str,
    reason: str,
    *,
    seat: str = _EXIT,
) -> None:
    now = clock.now()
    _note(
        store,
        ts_utc=format_ts_utc(now),
        correlation_id=correlation_id,
        idempotency_key=f"journal|refuse|{ticket_id}|{int(now * 1000)}",
        seat=seat,
        note_kind="note",
        text=f"{_AUTO} refused ticket={ticket_id} reason={reason}",
        refs=[ticket_id],
    )


def _append(store: LedgerStore, rows: list[dict[str, Any]]) -> None:
    try:
        store.append_batch(rows)
    except sqlite3.IntegrityError as exc:
        raise PaperPathError("already_placed", "this order was already recorded") from exc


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


def _decision_exists(store: LedgerStore, decision_id: str) -> bool:
    for event in store.read(types=["OrderPlaced"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("decision_id") == decision_id:
            return True
    return False
