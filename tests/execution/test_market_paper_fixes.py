"""Fresh auto approvals, calling-seat notes, and one equity base. No network."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from pumpgrok.cli import main
from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_OK
from pumpgrok.config.settings import Settings, load_settings
from pumpgrok.core.approvals import ApprovalRecord
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.execution.market_paper import (
    _guard_entry,
    auto_size_lamports,
    record_risk_verdict,
    require_matching_equity,
    run_auto_entry,
)
from pumpgrok.execution.market_quotes import MarketMark, MarketQuoteError
from pumpgrok.execution.paper_roundtrip import PaperPathError, ledger_state
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.tools import ensure_paper_genesis

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "src" / "pumpgrok" / "config" / "operators" / "aggressive-paper.toml"
MINT = "So11111111111111111111111111111111111111112"
TICKET = "SOL-20261205-001"
START = 1_769_900_000.0
STALE_ID = "apr-01M93KZA8RV6JXTYTMM31XDC83"
SNIPER = "bot-04-sniper"
RISK = "bot-02-risk"
HALF = 500_000_000
DAILY_LOSS = 30_000_000
DRAWDOWN_LOSS = 80_000_000


def _settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PUMPGROK_CONFIG", str(OVERLAY))
    loaded = load_settings()
    paper = loaded.paper.model_copy(update={"auto_approve": True})
    return loaded.model_copy(update={"paper": paper})


def _mark(now: float, lamports: int) -> MarketMark:
    out = lamports // 1000 if lamports else 0
    return MarketMark(
        mint=MINT,
        source="jupiter+dexscreener",
        fetched_at=now,
        max_age_s=60,
        sol_usd=Decimal("100"),
        price_lamports_per_base=Decimal(1000),
        liquidity_usd=Decimal("1000000"),
        decimals=6,
        in_amount=lamports,
        out_amount=out,
        price_impact_ratio=Decimal("0.01"),
        other_amount_threshold=out,
        quote_id="q-fresh",
    )


class FailOnce:
    def __init__(self) -> None:
        self.calls = 0

    async def sol_usd(self, now: float) -> Decimal:
        del now
        return Decimal("100")

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> MarketMark:
        del mint, slippage_bps
        self.calls += 1
        if self.calls == 1:
            raise MarketQuoteError("quote_missing", "jupiter quote is missing size")
        return _mark(now, lamports)

    async def mark(self, mint: str, now: float) -> MarketMark:
        del mint
        return _mark(now, 0)

    async def sell(self, mint: str, token_units: int, slippage_bps: int, now: float) -> MarketMark:
        del mint, token_units, slippage_bps
        return _mark(now, 0)


def _ticket(store: LedgerStore, clock: FixtureClock) -> None:
    store.append(
        ts_utc=format_ts_utc(clock.now()),
        source="paper",
        correlation_id="desk",
        idempotency_key=f"ticket:{TICKET}",
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": "desk",
            "note_kind": "ticket",
            "text": f"{TICKET} {MINT} PENDING_HUMAN",
            "refs": [TICKET],
        },
    )


def _plant_stale(store: LedgerStore, clock: FixtureClock) -> None:
    at = datetime.fromtimestamp(clock.now(), UTC)
    approval = ApprovalRecord(
        id=STALE_ID,
        kind="autonomous_paper",
        ticket_id=TICKET,
        mint=MINT,
        size_lamports=10_000_000,
        max_slippage_bps=300,
        approved_by="risk_engine",
        raw_message=(
            f"auto/paper buy ticket={TICKET} mint={MINT} "
            "size_lamports=10000000 slippage_bps=300 clear_at=2026-01-01T00:00:00.000000Z"
        ),
        at=at,
    )
    store.append(
        ts_utc=format_ts_utc(clock.now()),
        source="paper",
        correlation_id="desk",
        idempotency_key=f"approval|{approval.id}",
        type="ApprovalRecorded",
        payload={
            "source": "paper",
            "id": approval.id,
            "kind": approval.kind,
            "approved_by": approval.approved_by,
            "at": approval.at.isoformat(),
            "ticket_id": TICKET,
            "mint": MINT,
            "size_lamports": 10_000_000,
            "token_units": 0,
            "max_slippage_bps": 300,
            "exit_rule_id": "",
            "raw_message": approval.raw_message,
            "consumed": False,
        },
    )


def _loss(store: LedgerStore, clock: FixtureClock, lamports: int, key: str) -> None:
    store.append(
        ts_utc=format_ts_utc(clock.now()),
        source="paper",
        correlation_id="desk",
        idempotency_key=key,
        type="FillRecorded",
        payload={
            "source": "paper",
            "order_id": key,
            "decision_id": key,
            "side": "sell",
            "mint": MINT,
            "filled_lamports": lamports,
            "filled_units": 1,
            "filled_fraction": "1",
            "price_avg": "1",
            "cash_delta_lamports": -lamports,
            "route": "quote",
        },
    )


def _rows() -> list[dict[str, object]]:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        return list(store.read(limit=None))
    finally:
        store.close()


def test_each_attempt_mints_a_fresh_approval_and_records_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch)
    clock = FixtureClock(START)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        ensure_paper_genesis(store, settings.risk)
        _ticket(store, clock)
        record_risk_verdict(store, ticket_id=TICKET, mint=MINT, verdict="CLEAR", clock=clock)
        _plant_stale(store, clock)
        book = FailOnce()
        with pytest.raises(PaperPathError, match="missing size"):
            asyncio.run(
                run_auto_entry(
                    book=book,
                    store=store,
                    settings=settings,
                    clock=clock,
                    ticket_id=TICKET,
                    decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    correlation_id="desk",
                    seat=SNIPER,
                )
            )
        clock.advance_to(START + 1)
        bought = asyncio.run(
            run_auto_entry(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=TICKET,
                decision_id="01ARZ3NDEKTSV4RRFFQ69G5FBV",
                correlation_id="desk",
                seat=SNIPER,
            )
        )
    finally:
        store.close()
    size = auto_size_lamports(settings.risk, settings.risk.paper_equity_lamports)
    assert size != 10_000_000
    assert bought["size_lamports"] == size
    rows = _rows()
    approvals = [row["payload"] for row in rows if row["type"] == "ApprovalRecorded"]
    by_id: dict[str, dict[str, object]] = {}
    for payload in approvals:
        assert isinstance(payload, dict)
        by_id[str(payload["id"])] = payload
    assert by_id[STALE_ID]["consumed"] is True
    assert all(item["approved_by"] == "risk_engine" for item in by_id.values())
    consumed_fresh = [
        item
        for item in by_id.values()
        if item["id"] != STALE_ID and item["consumed"] is True and item["size_lamports"] == size
    ]
    # The failed attempt and the fill each minted one approval at the current size.
    assert len(consumed_fresh) == 2
    assert all("clear_at=" in str(item["raw_message"]) for item in consumed_fresh)
    notes = [row["payload"] for row in rows if row["type"] == "JournalNote"]
    superseded = [
        note
        for note in notes
        if isinstance(note, dict) and "superseded approval=" in str(note.get("text"))
    ]
    assert len(superseded) >= 2
    assert all(note["seat"] == SNIPER for note in superseded)
    buy_notes = [
        note
        for note in notes
        if isinstance(note, dict) and str(note.get("text")).startswith("auto/paper buy")
    ]
    assert buy_notes and all(note["seat"] == SNIPER for note in buy_notes)
    verdicts = [
        note for note in notes if isinstance(note, dict) and note.get("note_kind") == "verdict"
    ]
    assert verdicts and all(note["seat"] == RISK for note in verdicts)
    orders = [row["payload"] for row in rows if row["type"] == "OrderPlaced"]
    assert len(orders) == 1 and isinstance(orders[0], dict)
    assert orders[0]["seat"] == SNIPER
    assert orders[0]["size_lamports"] == size


def test_mismatched_equity_refuses_before_an_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch)
    clock = FixtureClock(START)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        ensure_paper_genesis(store, settings.risk)
        _ticket(store, clock)
        record_risk_verdict(store, ticket_id=TICKET, mint=MINT, verdict="CLEAR", clock=clock)
        small = settings.model_copy(
            update={"risk": settings.risk.model_copy(update={"paper_equity_sol": Decimal("0.5")})}
        )
        with pytest.raises(PaperPathError, match="paper equity mismatch") as raised:
            asyncio.run(
                run_auto_entry(
                    book=FailOnce(),
                    store=store,
                    settings=small,
                    clock=clock,
                    ticket_id=TICKET,
                    decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    correlation_id="desk",
                )
            )
    finally:
        store.close()
    assert "10000000000" in str(raised.value)
    assert "500000000" in str(raised.value)
    assert [row for row in _rows() if row["type"] == "OrderPlaced"] == []


def test_halts_trip_from_the_half_sol_ledger_base(tmp_path: Path) -> None:
    """0.03 SOL is 6% of 0.5 SOL. 0.08 SOL is 16% of 0.5 SOL and under both caps of 10 SOL."""
    clock = FixtureClock(START)
    half = RiskBudget(paper_equity_sol=Decimal("0.5"))
    ten = RiskBudget(paper_equity_sol=Decimal("10"))
    daily = LedgerStore(tmp_path / "daily.sqlite")
    try:
        daily.set_meta("initial_equity_lamports", str(HALF))
        _loss(daily, clock, DAILY_LOSS, "daily-loss")
        folded = ledger_state(daily, clock, ten)
        assert folded.day_start_equity_lamports == HALF
        assert folded.peak_equity_lamports == HALF
        assert require_matching_equity(daily, half) == HALF
        assert auto_size_lamports(half, HALF) == int(Decimal(HALF) * half.max_trade_fraction)
        with pytest.raises(PaperPathError, match="daily loss"):
            _guard_entry(folded, ten)
    finally:
        daily.close()
    wide = LedgerStore(tmp_path / "wide.sqlite")
    try:
        wide.set_meta("initial_equity_lamports", str(ten.paper_equity_lamports))
        _loss(wide, clock, DAILY_LOSS, "daily-loss")
        calm = ledger_state(wide, clock, ten)
    finally:
        wide.close()
    _guard_entry(calm, ten)
    drawn = LedgerStore(tmp_path / "drawdown.sqlite")
    try:
        drawn.set_meta("initial_equity_lamports", str(HALF))
        _loss(drawn, clock, DRAWDOWN_LOSS, "drawdown-loss")
        drawn.append(
            ts_utc=format_ts_utc(clock.now()),
            source="paper",
            correlation_id="desk",
            idempotency_key="roll",
            type="DailyRollover",
            payload={
                "source": "paper",
                "day_utc": format_ts_utc(clock.now())[:10],
                "day_start_equity_lamports": HALF - DRAWDOWN_LOSS,
                "prior_day_json": "{}",
                "open_positions": [],
            },
        )
        state = ledger_state(drawn, clock, ten)
        assert state.peak_equity_lamports == HALF
        assert state.day_start_equity_lamports == HALF - DRAWDOWN_LOSS
        with pytest.raises(PaperPathError, match="drawdown"):
            _guard_entry(state, ten)
    finally:
        drawn.close()
    tall = LedgerStore(tmp_path / "tall.sqlite")
    try:
        tall.set_meta("initial_equity_lamports", str(ten.paper_equity_lamports))
        _loss(tall, clock, DRAWDOWN_LOSS, "drawdown-loss")
        tall.append(
            ts_utc=format_ts_utc(clock.now()),
            source="paper",
            correlation_id="desk",
            idempotency_key="roll",
            type="DailyRollover",
            payload={
                "source": "paper",
                "day_utc": format_ts_utc(clock.now())[:10],
                "day_start_equity_lamports": ten.paper_equity_lamports - DRAWDOWN_LOSS,
                "prior_day_json": "{}",
                "open_positions": [],
            },
        )
        untouched = ledger_state(tall, clock, ten)
    finally:
        tall.close()
    _guard_entry(untouched, ten)


def test_doctor_fails_closed_on_equity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PUMPGROK_RISK__PAPER_EQUITY_SOL", "0.5")
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        store.set_meta("initial_equity_lamports", "10000000000")
    finally:
        store.close()
    assert main(["doctor"]) == EXIT_CONFIG
    captured = capsys.readouterr()
    assert "paper equity mismatch" in captured.err
    assert "fail  paper-equity" in captured.out
    assert "exit 1" in captured.out
    assert main(["doctor", "--json"]) == EXIT_CONFIG
    assert "paper equity mismatch" in capsys.readouterr().err


def test_doctor_matches_when_genesis_equals_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PUMPGROK_RISK__PAPER_EQUITY_SOL", "0.5")
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        store.set_meta("initial_equity_lamports", str(HALF))
    finally:
        store.close()
    assert main(["doctor"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "paper equity mismatch" not in out
    assert "exit 0" in out
