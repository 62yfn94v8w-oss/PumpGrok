"""Paper round trip: ticket, operator approval, one buy, one rule sell, ledger."""

from __future__ import annotations

import asyncio
import json
import os
from decimal import ROUND_HALF_UP
from pathlib import Path

import pytest

from pumpgrok.cli.approvals import approval_verb
from pumpgrok.cli.codes import EXIT_OK
from pumpgrok.cli.paper_cycle import _tools, exit_verb, sniper_place_verb
from pumpgrok.cli.parsing import build_parser
from pumpgrok.config.settings import load_settings
from pumpgrok.core.errors import OrderUnknownError
from pumpgrok.core.ids import IdFactory
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.engine.models import PRICE_SCALE
from pumpgrok.execution.curve_math import spot
from pumpgrok.execution.paper_roundtrip import (
    UNKNOWN_RESULT,
    PaperPathError,
    place_approved_buy,
    place_rule_sell,
    plan_exit,
    sell_units,
)
from pumpgrok.ledger import operator_choices as oc
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.replay.rng import make_rng
from pumpgrok.tools import ensure_paper_genesis

from .replay_support import replay_authority, tick

MINT = "So11111111111111111111111111111111111111112"
OTHER = "So22222222222222222222222222222222222222222"
THIRD = "So33333333333333333333333333333333333333333"
FOURTH = "So44444444444444444444444444444444444444444"
S0 = 42_000_000_000
T0 = 766_428_571_428_571
START = 1_769_900_000.0
SELL_AT = START + 120.0
TICKET = "SOL-20260201-001"


def _settings(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    return load_settings()


def _open(clock: FixtureClock) -> LedgerStore:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    ensure_paper_genesis(store, RiskBudget())
    return store


def _ticket_and_clear(store: LedgerStore, clock: FixtureClock) -> None:
    ts = format_ts_utc(clock.now())
    store.append(
        ts_utc=ts,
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
    store.append(
        ts_utc=ts,
        source="paper",
        correlation_id="desk",
        idempotency_key=f"clear:{TICKET}",
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": "bot-02-risk",
            "note_kind": "verdict",
            "text": f"RISK verdict=CLEAR mint={MINT} ticket={TICKET}",
            "refs": [TICKET],
        },
    )


def _record(
    monkeypatch: pytest.MonkeyPatch, settings, clock: FixtureClock, kind: str, size: str
) -> None:
    phrase = f"APPROVE {TICKET} {MINT} {size} max slippage 3%"
    monkeypatch.setattr("builtins.input", lambda _prompt: phrase)
    args = build_parser().parse_args(
        [
            "approval",
            "record",
            "--kind",
            kind,
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            size,
            "--slippage",
            "3%",
            "--sol-usd",
            "192",
        ]
    )
    assert approval_verb(args, settings, clock=clock) == EXIT_OK


def _rows() -> list[dict]:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        return list(store.read(limit=None))
    finally:
        store.close()


def test_sell_units_are_full_except_take_profit_half() -> None:
    assert sell_units(10, "stop_loss") == 10
    assert sell_units(10, "trailing_stop") == 10
    assert sell_units(10, "take_profit") == 5
    with pytest.raises(PaperPathError):
        sell_units(1, "take_profit")


def test_unknown_send_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    clock = FixtureClock(START)
    store = _open(clock)
    try:
        _ticket_and_clear(store, clock)
    finally:
        store.close()
    settings = _settings(monkeypatch)
    _record(monkeypatch, settings, clock, "human_buy", "$3.84")
    calls = {"place": 0}

    async def quote(_payload: object) -> dict[str, object]:
        return {"quote_id": "q1", "out_amount": 5}

    async def simulate(_payload: object) -> dict[str, object]:
        return {"would_fill": True}

    async def place(_payload: object) -> dict[str, object]:
        calls["place"] += 1
        raise OrderUnknownError("confirmation_timeout", "timed out", stage="CONFIRMING")

    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        result = asyncio.run(
            place_approved_buy(
                quote_tool=quote,
                simulate_tool=simulate,
                place_tool=place,
                store=store,
                budget=settings.risk,
                clock=clock,
                ticket_id=TICKET,
                decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                correlation_id="desk",
            )
        )
    finally:
        store.close()
    assert calls["place"] == 1
    assert result["status"] == "unknown"
    assert result["report"] == UNKNOWN_RESULT
    assert [row for row in _rows() if row["type"] == "OrderPlaced"] == []


def test_three_open_positions_block_the_next_buy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FixtureClock(START)
    store = _open(clock)
    try:
        for index, mint in enumerate((OTHER, THIRD, FOURTH)):
            store.append(
                ts_utc=format_ts_utc(clock.now()),
                source="paper",
                correlation_id="desk",
                idempotency_key=f"pos-{index}",
                type="PositionOpened",
                payload={
                    "source": "paper",
                    "mint": mint,
                    "price_entry": "0.00001",
                    "token_units": 1_000,
                    "cost_basis_lamports": 20_000_000,
                    "opened_ts_utc": format_ts_utc(clock.now()),
                    "symbol": "TST",
                    "creator": "",
                    "ticket_id": f"SOL-20260201-00{index + 2}",
                    "score": "0.8",
                },
            )
    finally:
        store.close()

    async def unused(_payload: object) -> dict[str, object]:
        raise AssertionError("no tool runs once three positions are open")

    settings = _settings(monkeypatch)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        with pytest.raises(PaperPathError, match="cap"):
            asyncio.run(
                place_approved_buy(
                    quote_tool=unused,
                    simulate_tool=unused,
                    place_tool=unused,
                    store=store,
                    budget=settings.risk,
                    clock=clock,
                    ticket_id=TICKET,
                    decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    correlation_id="desk",
                )
            )
    finally:
        store.close()


@pytest.mark.usefixtures("roster_operator_grants")
def test_paper_round_trip_stop_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ticket, TTY approval, one buy, one stop-loss sell, ledger receipts."""
    summary = _trade_round(
        tmp_path,
        monkeypatch,
        capsys,
        second_s=S0 // 2,
        rule="stop_loss",
        closes=True,
    )
    print(json.dumps(summary, sort_keys=True))


@pytest.mark.usefixtures("roster_operator_grants")
def test_take_profit_sells_half(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = _trade_round(
        tmp_path,
        monkeypatch,
        capsys,
        second_s=S0 * 3,
        rule="take_profit",
        closes=False,
    )
    assert summary["sell"]["token_units"] < summary["opened_units"]
    assert summary["sell"]["token_units"] * 2 == summary["opened_units"] - (
        summary["opened_units"] % 2
    )


@pytest.mark.usefixtures("roster_operator_grants")
def test_trailing_stop_sells_the_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    clock = FixtureClock(START)
    store = _open(clock)
    try:
        _ticket_and_clear(store, clock)
    finally:
        store.close()
    settings = _settings(monkeypatch)
    dataset = replay_authority(
        tmp_path,
        clock,
        [
            tick(START, MINT, S0, T0),
            tick(SELL_AT, MINT, S0 * 6 // 5, T0),
        ],
    )
    _record(monkeypatch, settings, clock, "human_buy", "$3.84")
    capsys.readouterr()
    buy = _place_buy(settings, clock, capsys)
    assert buy["status"] == "filled"
    clock.advance_to(SELL_AT)
    opened = _opened_units()
    peak = int((spot(S0 * 2, T0) * PRICE_SCALE).to_integral_value(rounding=ROUND_HALF_UP))
    plan_store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        plan = asyncio.run(
            plan_exit(
                store=plan_store,
                curves=dataset.curves,
                clock=clock,
                budget=settings.risk,
                exits=settings.exits,
                ticket_id=TICKET,
                peak_scaled=peak,
            )
        )
    finally:
        plan_store.close()
    assert plan is not None
    assert plan.reason == "trailing_stop"
    assert plan.token_units == opened
    _record(monkeypatch, settings, clock, "human_sell", f"{plan.token_units} UNITS")
    sold = _place_sell_with_peak(settings, clock, tmp_path, peak)
    assert sold["status"] == "filled"
    assert sold["rule"] == "trailing_stop"
    closed = [row for row in _rows() if row["type"] == "PositionClosed"]
    assert len(closed) == 1
    assert closed[0]["payload"]["reason"] == "trailing_stop"


def _trade_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    second_s: int,
    rule: str,
    closes: bool,
) -> dict[str, object]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    clock = FixtureClock(START)
    store = _open(clock)
    try:
        _ticket_and_clear(store, clock)
    finally:
        store.close()
    settings = _settings(monkeypatch)
    dataset = replay_authority(
        tmp_path,
        clock,
        [tick(START, MINT, S0, T0), tick(SELL_AT, MINT, second_s, T0)],
    )
    _record(monkeypatch, settings, clock, "human_buy", "$3.84")
    assert "20000000" in capsys.readouterr().out
    buy = _place_buy(settings, clock, capsys)
    assert buy["status"] == "filled", buy
    clock.advance_to(SELL_AT)
    plan_store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        plan = asyncio.run(
            plan_exit(
                store=plan_store,
                curves=dataset.curves,
                clock=clock,
                budget=settings.risk,
                exits=settings.exits,
                ticket_id=TICKET,
            )
        )
    finally:
        plan_store.close()
    assert plan is not None, "exit rule did not fire"
    assert plan.reason == rule
    opened = _opened_units()
    _record(monkeypatch, settings, clock, "human_sell", f"{plan.token_units} UNITS")
    sell_args = build_parser().parse_args(
        ["exit", "place", "--ticket", TICKET, "--replay", str(dataset_dir(tmp_path))]
    )
    assert exit_verb(sell_args, settings, clock=clock) == EXIT_OK
    sell = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    rows = _rows()
    placed = [row for row in rows if row["type"] == "OrderPlaced"]
    assert [row["payload"]["side"] for row in placed] == ["buy", "sell"]
    consumed = [
        row
        for row in rows
        if row["type"] == "ApprovalRecorded" and row["payload"].get("consumed") is True
    ]
    assert {row["payload"]["kind"] for row in consumed} == {"human_buy", "human_sell"}
    closed = [row for row in rows if row["type"] == "PositionClosed"]
    assert (len(closed) == 1) is closes
    if closes:
        assert closed[0]["payload"]["reason"] == rule
    notes = [
        str(row["payload"]["text"])
        for row in rows
        if row["type"] == "JournalNote" and row["payload"].get("note_kind") == "note"
    ]
    assert any("paper buy status=filled" in note for note in notes)
    assert any("paper sell status=" in note for note in notes)
    assert all(UNKNOWN_RESULT not in note for note in notes)
    return {"buy": buy, "sell": sell, "opened_units": opened, "events": _event_names(rows)}


def dataset_dir(root: Path) -> Path:
    return root / "replay"


def _place_buy(
    settings, clock: FixtureClock, capsys: pytest.CaptureFixture[str]
) -> dict[str, object]:
    args = build_parser().parse_args(
        ["sniper", "place", "--ticket", TICKET, "--replay", str(dataset_dir(Path.cwd()))]
    )
    assert sniper_place_verb(args, settings, clock=clock) == EXIT_OK
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    return dict(body)


def _opened_units() -> int:
    for row in reversed(_rows()):
        if row["type"] == "PositionOpened":
            return int(row["payload"]["token_units"])
    raise AssertionError("no position opened")


def _event_names(rows: list[dict]) -> list[str]:
    return [str(row["type"]) for row in rows]


def _place_sell_with_peak(
    settings, clock: FixtureClock, root: Path, peak: int
) -> dict[str, object]:
    async def run() -> dict[str, object]:
        quote, simulate, place, client, replay = await _tools(
            settings, clock, str(dataset_dir(root)), "bot-06-exit"
        )
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(clock, make_rng(settings.replay.seed))
        try:
            return await place_rule_sell(
                quote_tool=quote,
                simulate_tool=simulate,
                place_tool=place,
                store=store,
                curves=replay.curves,
                clock=clock,
                budget=settings.risk,
                exits=settings.exits,
                ticket_id=TICKET,
                decision_id=ids.ulid(),
                correlation_id=ids.ulid(),
                peak_scaled=peak,
            )
        finally:
            store.close()
            await client.aclose()

    return asyncio.run(run())
