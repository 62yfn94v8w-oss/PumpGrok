"""Operator approval phrase: convert, match, expire, and refuse pipes."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from pumpgrok.cli.approvals import approval_verb
from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.paper_cycle import sniper_place_verb
from pumpgrok.cli.parsing import build_parser
from pumpgrok.config.settings import load_settings
from pumpgrok.core.desk_phrase import DeskPhraseError, parse_desk_phrase
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.execution.paper_roundtrip import assert_paper_budget, position_cap
from pumpgrok.ledger import operator_choices as oc
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.tools import ensure_paper_genesis

MINT = "So11111111111111111111111111111111111111112"
OTHER = "So22222222222222222222222222222222222222222"
START = 1_769_900_000.0
TICKET = "SOL-20260201-001"


def test_approval_help_renders() -> None:
    parser = build_parser()
    for command in ("prepare", "record"):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args(["approval", command, "--help"])
        assert caught.value.code == 0


def test_usd_and_sol_convert_once() -> None:
    usd = parse_desk_phrase(
        f"APPROVE {TICKET} {MINT} $3.84 max slippage 3%",
        sol_usd=Decimal("192"),
    )
    sol = parse_desk_phrase(f"APPROVE {TICKET} {MINT} 0.02 SOL max slippage 3%")
    units = parse_desk_phrase(f"APPROVE {TICKET} {MINT} 1500 UNITS max slippage 3%")
    assert usd.size_lamports == 20_000_000
    assert sol.size_lamports == 20_000_000
    assert usd.max_slippage_bps == 300
    assert units.token_units == 1500
    assert units.size_lamports is None


def test_near_match_is_not_an_approval() -> None:
    phrase = f"APPROVE {TICKET} {MINT} $3.84 max slippage 3%"
    with pytest.raises(DeskPhraseError):
        parse_desk_phrase(phrase.lower(), sol_usd=Decimal("192"))
    with pytest.raises(DeskPhraseError):
        parse_desk_phrase(f"APPROVE {TICKET} {MINT} $3.84 max slippage 3", sol_usd=Decimal("192"))
    with pytest.raises(DeskPhraseError):
        parse_desk_phrase(
            f"APPROVE {TICKET} {MINT} $3.84 please max slippage 3%",
            sol_usd=Decimal("192"),
        )


def test_budget_refuses_a_trade_above_the_token_cap() -> None:
    with pytest.raises(Exception, match="max_trade_fraction"):
        assert_paper_budget(
            RiskBudget(max_trade_fraction=Decimal("0.20"), max_token_fraction=Decimal("0.05"))
        )
    assert position_cap(RiskBudget(max_open_positions=5)) == 5


def _settings(monkeypatch: pytest.MonkeyPatch):
    for name in list(__import__("os").environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    return load_settings()


def _seed(clock: FixtureClock, ticket: str = TICKET, mint: str = MINT, *, age_s: float = 0) -> None:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        ensure_paper_genesis(store, RiskBudget())
        ts = format_ts_utc(clock.now())
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key=f"ticket:{ticket}",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "desk",
                "note_kind": "ticket",
                "text": f"{ticket} {mint} PENDING_HUMAN",
                "refs": [ticket],
            },
        )
        store.append(
            ts_utc=format_ts_utc(clock.now() - age_s),
            source="paper",
            correlation_id="desk",
            idempotency_key=f"clear:{ticket}",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "bot-02-risk",
                "note_kind": "verdict",
                "text": f"RISK verdict=CLEAR mint={mint} ticket={ticket}",
                "refs": [ticket],
            },
        )
    finally:
        store.close()


def _args(kind: str = "human_buy", size: str = "$3.84", mint: str = MINT) -> object:
    return build_parser().parse_args(
        [
            "approval",
            "record",
            "--kind",
            kind,
            "--ticket",
            TICKET,
            "--mint",
            mint,
            "--size",
            size,
            "--slippage",
            "3%",
            "--sol-usd",
            "192",
        ]
    )


def _approvals() -> list[dict[str, object]]:
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        return [row for row in store.read(limit=None) if row["type"] == "ApprovalRecorded"]
    finally:
        store.close()


def test_prepare_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch)
    args = build_parser().parse_args(
        [
            "approval",
            "prepare",
            "--kind",
            "human_buy",
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            "$3.84",
            "--slippage",
            "3%",
            "--sol-usd",
            "192",
        ]
    )
    assert approval_verb(args, settings) == EXIT_OK
    assert not PAPER_LEDGER_PATH.exists()


def test_pipe_and_mismatch_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FixtureClock(START)
    _seed(clock)
    settings = _settings(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    assert approval_verb(_args(), settings, clock=clock) == EXIT_CONFIG
    assert _approvals() == []

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    monkeypatch.setattr("builtins.input", lambda _prompt: "APPROVE nope")
    assert approval_verb(_args(), settings, clock=clock) == EXIT_CONFIG
    assert _approvals() == []
    captured = capsys.readouterr()
    key = (Path("var") / "operator" / oc.KEY_NAME).read_bytes()
    assert key not in captured.out.encode()
    assert key not in captured.err.encode()


def test_expired_ticket_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FixtureClock(START)
    _seed(clock, age_s=301)
    settings = _settings(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    called = {"n": 0}

    def _input(_prompt: str) -> str:
        called["n"] += 1
        return f"APPROVE {TICKET} {MINT} $3.84 max slippage 3%"

    monkeypatch.setattr("builtins.input", _input)
    assert approval_verb(_args(), settings, clock=clock) == EXIT_CONFIG
    assert called["n"] == 0
    assert _approvals() == []

    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        store.append(
            ts_utc=format_ts_utc(clock.now()),
            source="paper",
            correlation_id="desk",
            idempotency_key="clear-fresh",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "bot-02-risk",
                "note_kind": "verdict",
                "text": f"RISK verdict=CLEAR mint={MINT} ticket={TICKET}",
                "refs": [TICKET],
            },
        )
    finally:
        store.close()
    assert approval_verb(_args(), settings, clock=clock) == EXIT_OK
    assert approval_verb(_args(), settings, clock=clock) == EXIT_CONFIG
    assert len(_approvals()) == 1
    out = capsys.readouterr().out
    assert "20000000" in out
    assert (Path("var") / "operator" / oc.KEY_NAME).read_bytes() not in out.encode()


def test_mint_mismatch_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FixtureClock(START)
    _seed(clock, mint=MINT)
    settings = _settings(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt: f"APPROVE {TICKET} {OTHER} $3.84 max slippage 3%",
    )
    assert approval_verb(_args(mint=OTHER), settings, clock=clock) == EXIT_CONFIG
    assert _approvals() == []


def test_live_mode_refuses_before_a_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _settings(monkeypatch).model_copy(update={"mode": "live"})
    args = _args()
    assert approval_verb(args, settings) == EXIT_LIVE
    place = build_parser().parse_args(
        ["sniper", "place", "--ticket", TICKET, "--replay", "missing"]
    )
    assert sniper_place_verb(place, settings) == EXIT_LIVE
    assert not PAPER_LEDGER_PATH.exists()


def test_record_json_has_no_secret_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FixtureClock(START)
    _seed(clock)
    settings = _settings(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    oc.init_key(Path("var") / "operator")
    phrase = f"APPROVE {TICKET} {MINT} $3.84 max slippage 3%"
    monkeypatch.setattr("builtins.input", lambda _prompt: phrase)
    assert approval_verb(_args(), settings, clock=clock) == EXIT_OK
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["size_lamports"] == 20_000_000
    assert payload["max_slippage_bps"] == 300
    assert str(payload["by"]).startswith("human:")
    assert "bot-" not in str(payload["by"])
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        notes = [
            str(row["payload"]["text"])
            for row in store.read(limit=None)
            if row["type"] == "JournalNote" and row["payload"].get("note_kind") == "note"
        ]
    finally:
        store.close()
    assert any(TICKET in note and "human_buy" in note for note in notes)
