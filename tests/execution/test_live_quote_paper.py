"""Live-quote paper fills and opt-in auto paper. No network and no live send."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pumpgrok.cli.approvals import approval_verb
from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.paper_cycle import (
    build_market_book,
    exit_verb,
    paper_auto_verb,
    risk_verdict_verb,
    sniper_place_verb,
)
from pumpgrok.cli.parsing import build_parser
from pumpgrok.cli.verbs_state import _ticket_verb
from pumpgrok.config.settings import Settings, load_settings
from pumpgrok.execution.market_paper import (
    auto_size_lamports,
    latest_verdict,
    monitor_once,
    record_risk_verdict,
    require_auto_paper,
    run_auto_entry,
)
from pumpgrok.execution.market_quotes import (
    HttpQuoteBook,
    MarketMark,
    MarketQuoteError,
    enforce_buy,
    parse_jupiter_order,
)
from pumpgrok.execution.paper_roundtrip import PaperPathError
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, WallClock, format_ts_utc
from pumpgrok.tools import ensure_paper_genesis
from pumpgrok.tools.onchain.rpc import RpcError

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "src" / "pumpgrok" / "config" / "operators" / "aggressive-paper.toml"
MINT = "So11111111111111111111111111111111111111112"
TICKET = "SOL-20260201-001"
START = 1_769_900_000.0


def _settings(monkeypatch: pytest.MonkeyPatch, *, auto: bool) -> Settings:
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PUMPGROK_CONFIG", str(OVERLAY))
    loaded = load_settings()
    if not auto:
        return loaded
    paper = loaded.paper.model_copy(update={"auto_approve": True})
    return loaded.model_copy(update={"paper": paper})


def _mark(
    now: float,
    *,
    price: Decimal,
    in_amount: int,
    out_amount: int,
    impact: Decimal,
    max_age_s: float = 60.0,
) -> MarketMark:
    return MarketMark(
        mint=MINT,
        source="jupiter+dexscreener",
        fetched_at=now,
        max_age_s=max_age_s,
        sol_usd=Decimal("100"),
        price_lamports_per_base=price,
        liquidity_usd=Decimal("1000000"),
        decimals=6,
        in_amount=in_amount,
        out_amount=out_amount,
        price_impact_ratio=impact,
        other_amount_threshold=out_amount,
        quote_id="q-paper",
    )


class Scripted:
    """Prices the buy at 1000 lamports per base unit and the exit at ``exit_price``."""

    def __init__(self, exit_price: Decimal) -> None:
        self.exit_price = exit_price

    async def sol_usd(self, now: float) -> Decimal:
        del now
        return Decimal("100")

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> MarketMark:
        del mint, slippage_bps
        return _mark(
            now,
            price=Decimal(1000),
            in_amount=lamports,
            out_amount=lamports // 1000,
            impact=Decimal("0.01"),
        )

    async def mark(self, mint: str, now: float) -> MarketMark:
        del mint
        return _mark(now, price=self.exit_price, in_amount=0, out_amount=0, impact=Decimal(0))

    async def sell(self, mint: str, token_units: int, slippage_bps: int, now: float) -> MarketMark:
        del mint, slippage_bps
        return _mark(
            now,
            price=self.exit_price,
            in_amount=token_units,
            out_amount=token_units * int(self.exit_price),
            impact=Decimal("0.01"),
        )


def _open(clock: FixtureClock, settings: Settings) -> LedgerStore:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    ensure_paper_genesis(store, settings.risk)
    return store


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


def _rows() -> list[dict[str, object]]:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        return list(store.read(limit=None))
    finally:
        store.close()


def test_jupiter_quote_without_impact_keeps_the_size() -> None:
    """A missing impact is filled from the mid later. A missing out amount refuses."""
    in_amount, out_amount, impact, *_rest = parse_jupiter_order(
        {"inAmount": "10", "outAmount": "20"}
    )
    assert (in_amount, out_amount, impact) == (10, 20, None)
    with pytest.raises(MarketQuoteError, match="missing size"):
        parse_jupiter_order({"inAmount": "10"})


def test_slippage_bound_comes_from_the_caller() -> None:
    now = START
    wide = _mark(now, price=Decimal(1000), in_amount=1000, out_amount=1, impact=Decimal("0.02"))
    enforce_buy(wide, lamports=1000, slippage_bps=300, now=now, liquidity_multiple=1)
    tight = _mark(now, price=Decimal(1000), in_amount=1000, out_amount=1, impact=Decimal("0.04"))
    with pytest.raises(MarketQuoteError, match="slippage"):
        enforce_buy(tight, lamports=1000, slippage_bps=300, now=now, liquidity_multiple=1)
    stale = _mark(
        now - 120,
        price=Decimal(1000),
        in_amount=1000,
        out_amount=1,
        impact=Decimal("0.01"),
    )
    with pytest.raises(MarketQuoteError, match="freshness"):
        enforce_buy(stale, lamports=1000, slippage_bps=300, now=now, liquidity_multiple=1)


def test_size_and_position_cap_follow_the_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=True)
    assert auto_size_lamports(settings.risk, settings.risk.paper_equity_lamports) == int(
        Decimal(settings.risk.paper_equity_lamports) * settings.risk.max_trade_fraction
    )
    clock = FixtureClock(START)
    store = _open(clock, settings)
    try:
        for index in range(settings.risk.max_open_positions):
            store.append(
                ts_utc=format_ts_utc(clock.now()),
                source="paper",
                correlation_id="desk",
                idempotency_key=f"pos-{index}",
                type="PositionOpened",
                payload={
                    "source": "paper",
                    "mint": f"Mint{index:040d}"[:44],
                    "price_entry": "1",
                    "token_units": 10,
                    "cost_basis_lamports": 10,
                    "opened_ts_utc": format_ts_utc(clock.now()),
                    "symbol": "",
                    "creator": "",
                    "ticket_id": f"SOL-20260201-{index + 2:03d}",
                    "score": "0",
                },
            )
        _ticket(store, clock)
        record_risk_verdict(store, ticket_id=TICKET, mint=MINT, verdict="CLEAR", clock=clock)
    finally:
        store.close()
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        with pytest.raises(PaperPathError, match="cap"):
            asyncio_run(
                run_auto_entry(
                    book=Scripted(Decimal(800)),
                    store=store,
                    settings=settings,
                    clock=clock,
                    ticket_id=TICKET,
                    decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    correlation_id="desk",
                )
            )
    finally:
        store.close()
    assert [row for row in _rows() if row["type"] == "OrderPlaced"] == []


def test_kill_and_conditional_do_not_auto_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=True)
    for word in ("KILL", "CONDITIONAL"):
        clock = FixtureClock(START)
        store = _open(clock, settings)
        try:
            _ticket(store, clock)
            record_risk_verdict(store, ticket_id=TICKET, mint=MINT, verdict=word, clock=clock)
        finally:
            store.close()
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        try:
            with pytest.raises(PaperPathError, match=word):
                asyncio_run(
                    run_auto_entry(
                        book=Scripted(Decimal(800)),
                        store=store,
                        settings=settings,
                        clock=clock,
                        ticket_id=TICKET,
                        decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                        correlation_id="desk",
                    )
                )
        finally:
            store.close()
        approvals = [row for row in _rows() if row["type"] == "ApprovalRecorded"]
        assert approvals == []
        # A fresh ledger per verdict: the file is the same path, so wipe it.
        Path(PAPER_LEDGER_PATH).unlink()


def test_auto_off_still_requires_a_human_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=False)
    with pytest.raises(PaperPathError, match="auto_approve"):
        require_auto_paper(settings)
    with pytest.raises(ValidationError, match="auto_approve is refused"):
        Settings(mode="live", paper=settings.paper.model_copy(update={"auto_approve": True}))


def test_clear_ticket_buys_once_and_stop_sells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ticket create, RISK CLEAR, auto buy, exit sell, ledger receipts."""
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=True)
    book = Scripted(_through_stop(settings))
    monkeypatch.setattr(
        "pumpgrok.cli.paper_cycle.build_market_book",
        lambda _settings, _client, _clock: book,
    )
    created = build_parser().parse_args(
        ["ticket", "create", "--mint", MINT, "--ticket", TICKET, "--status", "PENDING_HUMAN"]
    )
    assert _ticket_verb(created, settings) == EXIT_OK
    verdict = build_parser().parse_args(
        ["risk", "verdict", "--ticket", TICKET, "--mint", MINT, "--verdict", "CLEAR"]
    )
    assert risk_verdict_verb(verdict, settings) == EXIT_OK
    bought = build_parser().parse_args(["paper", "auto", "--ticket", TICKET])
    assert paper_auto_verb(bought, settings) == EXIT_OK
    sold = build_parser().parse_args(["exit", "monitor", "--ticket", TICKET, "--live", "--once"])
    assert exit_verb(sold, settings) == EXIT_OK
    capsys.readouterr()
    rows = _rows()
    notes = [
        str(row["payload"]["text"])  # type: ignore[index]
        for row in rows
        if row["type"] == "JournalNote"
    ]
    assert f"RISK verdict=CLEAR mint={MINT} ticket={TICKET}" in notes
    assert any(note.startswith("auto/paper buy") for note in notes)
    assert any("auto/paper sell" in note and "rule=stop_loss" in note for note in notes)
    approvals = [row["payload"] for row in rows if row["type"] == "ApprovalRecorded"]
    assert approvals
    assert all(item["kind"] == "autonomous_paper" for item in approvals)  # type: ignore[index]
    assert all(item["approved_by"] == "risk_engine" for item in approvals)  # type: ignore[index]
    assert any(str(item["raw_message"]).startswith("auto/paper") for item in approvals)  # type: ignore[index]
    sides = [
        row["payload"]["side"]  # type: ignore[index]
        for row in rows
        if row["type"] == "OrderPlaced"
    ]
    assert sides == ["buy", "sell"]
    fills = [row["payload"] for row in rows if row["type"] == "FillRecorded"]
    assert fills and all(item["route"] == "quote" for item in fills)  # type: ignore[index]
    closed = [row["payload"] for row in rows if row["type"] == "PositionClosed"]
    assert len(closed) == 1
    assert closed[0]["reason"] == "stop_loss"  # type: ignore[index]
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        found = latest_verdict(store, TICKET, MINT)
    finally:
        store.close()
    assert found is not None and found[0] == "CLEAR"


def test_take_profit_sells_half_from_configured_percent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=True)
    clock = FixtureClock(START)
    store = _open(clock, settings)
    try:
        _ticket(store, clock)
        record_risk_verdict(store, ticket_id=TICKET, mint=MINT, verdict="CLEAR", clock=clock)
    finally:
        store.close()
    gain = Decimal(1) + (Decimal(str(settings.exits.take_profit_pct)) + Decimal(1)) / Decimal(100)
    book = Scripted(Decimal(1000) * gain)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        bought = asyncio_run(
            run_auto_entry(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=TICKET,
                decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                correlation_id="desk",
            )
        )
        opened = int(bought["out_amount"])
        clock.advance_to(START + 1)
        sold = asyncio_run(
            monitor_once(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=TICKET,
                decision_id="01ARZ3NDEKTSV4RRFFQ69G5FBV",
                correlation_id="desk",
            )
        )
    finally:
        store.close()
    assert sold["rule"] == "take_profit"
    assert int(sold["token_units"]) * 2 == opened - (opened % 2)
    assert [row for row in _rows() if row["type"] == "PositionClosed"] == []


def test_live_mode_still_refuses_the_human_verb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=False).model_copy(update={"mode": "live"})
    args = build_parser().parse_args(
        [
            "approval",
            "record",
            "--kind",
            "human_buy",
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            "0.02 SOL",
            "--slippage",
            "3%",
        ]
    )
    assert approval_verb(args, settings) == EXIT_LIVE
    place = build_parser().parse_args(["sniper", "place", "--ticket", TICKET, "--live"])
    assert sniper_place_verb(place, settings) == EXIT_LIVE


def test_rpc_failure_refuses_and_does_not_log_the_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken:
        async def call(self, method: str, params: list[object]) -> dict[str, object]:
            assert method == "getAccountInfo"
            raise RpcError("https://secret.example/rpc?api_key=should-not-leak")

    book = HttpQuoteBook(
        httpx.AsyncClient(),
        WallClock(),
        quote_url="https://api.jup.ag/swap/v2/order",
        max_age_s=60,
        use_rpc=True,
        rpc=Broken(),  # type: ignore[arg-type]
    )
    caplog.set_level(logging.WARNING)
    with pytest.raises(MarketQuoteError, match="rpc mint"):
        asyncio_run(book._confirm_mint(MINT))
    text = " ".join(record.getMessage() for record in caplog.records)
    assert "secret.example" not in text
    assert "api_key" not in text
    quiet = HttpQuoteBook(
        httpx.AsyncClient(),
        WallClock(),
        quote_url="https://api.jup.ag/swap/v2/order",
        max_age_s=60,
        use_rpc=False,
        rpc=Broken(),  # type: ignore[arg-type]
    )
    asyncio.run(quiet._confirm_mint(MINT))


def test_live_book_reads_the_configured_rpc_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=False)
    book = build_market_book(settings, httpx.AsyncClient(), WallClock())
    assert book._use_rpc is True
    assert book._rpc_endpoints[0] == "https://mainnet.helius-rpc.com"
    assert book._api_key_hosts == ("mainnet.helius-rpc.com",)


def test_execute_url_is_refused() -> None:
    with pytest.raises(MarketQuoteError, match="quote endpoint"):
        HttpQuoteBook(
            httpx.AsyncClient(),
            WallClock(),
            quote_url="https://api.jup.ag/swap/v2/execute",
            max_age_s=60,
        )


def _through_stop(settings: Settings) -> Decimal:
    """A mark one point past the configured stop, so the comparison is not a float edge."""
    step = Decimal(str(settings.exits.stop_loss_pct)) + Decimal(1)
    return Decimal(1000) * (Decimal(1) - step / Decimal(100))


def asyncio_run(awaitable: object) -> dict[str, object]:
    result = asyncio.run(awaitable)  # type: ignore[arg-type]
    return {} if result is None else dict(result)


def test_missing_quote_body_is_not_a_guess() -> None:
    body = json.loads('{"inAmount": "5", "outAmount": "0", "priceImpact": "1"}')
    with pytest.raises(MarketQuoteError):
        parse_jupiter_order(body)


def test_auto_command_without_the_flag_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch, auto=False)
    created = build_parser().parse_args(
        ["ticket", "create", "--mint", MINT, "--ticket", TICKET, "--status", "PENDING_HUMAN"]
    )
    assert _ticket_verb(created, settings) == EXIT_OK
    verdict = build_parser().parse_args(
        ["risk", "verdict", "--ticket", TICKET, "--mint", MINT, "--verdict", "CLEAR"]
    )
    assert risk_verdict_verb(verdict, settings) == EXIT_OK
    bought = build_parser().parse_args(["paper", "auto", "--ticket", TICKET])
    assert paper_auto_verb(bought, settings) == EXIT_CONFIG
    assert [row for row in _rows() if row["type"] == "OrderPlaced"] == []
