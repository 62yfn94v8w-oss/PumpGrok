"""Paper ledger rotate archives the file and carries operator choices."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pumpgrok.cli import main
from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.ledger_rotate import ledger_rotate_verb
from pumpgrok.cli.parsing import build_parser
from pumpgrok.config.settings import load_settings
from pumpgrok.core.manifests import roster_tool_names
from pumpgrok.ledger import operator_choices as oc
from pumpgrok.ledger.autonomy import autonomy_rows, read_autonomy
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.rotate import LedgerRotateError, rotate_paper_ledger, rotate_phrase
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import format_ts_utc

NOW = datetime(2026, 12, 5, 17, 0, tzinfo=UTC)
SEAT = "bot-01-scout"


def test_live_mode_refuses_before_any_move(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.sqlite"
    store = LedgerStore(ledger)
    try:
        store.set_meta("initial_equity_lamports", "10000000000")
    finally:
        store.close()
    with pytest.raises(LedgerRotateError, match="paper-only"):
        rotate_paper_ledger(
            equity_lamports=500_000_000,
            by="human:ada",
            seat="desk",
            now=NOW,
            ledger_path=ledger,
            mode="live",
        )
    assert ledger.is_file()
    assert list((tmp_path / "ledger-archive").glob("*")) == []


def test_rotate_archives_and_carries_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    operator = Path("var") / "operator"
    oc.init_key(operator)
    ledger = PAPER_LEDGER_PATH
    store = LedgerStore(ledger)
    tool = sorted(roster_tool_names(oc.DEFAULT_CONTRACTS_DIR, SEAT))[0]
    try:
        store.set_meta("initial_equity_lamports", "10000000000")
        store.append(
            ts_utc=format_ts_utc(NOW.timestamp()),
            source="paper",
            correlation_id="desk",
            idempotency_key="ticket-old",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "desk",
                "note_kind": "ticket",
                "text": "old ticket stays in the archive",
                "refs": ["SOL-20260101-001"],
            },
        )
        oc.record_tool_choice(
            store, seat=SEAT, tool=tool, decision="allow", now=NOW, operator_dir=operator
        )
        store.append_batch(
            autonomy_rows(
                "autonomous-paper",
                "human:ada",
                previous="manual-ticket",
                ts_utc=format_ts_utc(NOW.timestamp()),
                source="paper",
                correlation_id="desk",
            )
        )
    finally:
        store.close()
    result = rotate_paper_ledger(
        equity_lamports=500_000_000,
        by="human:ada",
        seat="desk",
        now=NOW,
        ledger_path=ledger,
        mode="paper",
    )
    archive = Path(str(result["archive"]))
    assert archive.is_file()
    assert ledger.is_file()
    assert archive.resolve() != ledger.resolve()
    fresh = LedgerStore(ledger)
    old = LedgerStore(archive)
    try:
        assert fresh.get_meta("initial_equity_lamports") == "500000000"
        assert read_autonomy(fresh) == "autonomous-paper"
        notes = fresh.read(types=["JournalNote"], limit=None)
        text = " ".join(str(row["payload"].get("text")) for row in notes)
        assert "ledger-rotate carried" in text
        assert "not_carried=tickets" in text
        assert oc.read_authority(operator, ledger)[f"tool:{SEAT}:{tool}"].allowed
        archived_notes = old.read(types=["JournalNote"], limit=None)
        archived = " ".join(str(row["payload"].get("text", "")) for row in archived_notes)
        assert "old ticket stays in the archive" in archived
    finally:
        fresh.close()
        old.close()
    assert any(str(item).startswith("operator_choice:") for item in result["carried"])
    assert "autonomy_level" in result["carried"]


def test_cli_refuses_a_pipe_and_live_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in list(__import__("os").environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("pumpgrok.cli.ledger_rotate._stdio_is_interactive", lambda: False)
    code = main(
        [
            "state",
            "ledger-rotate",
            "--equity-sol",
            "0.5",
            "--by",
            "human:ada",
            "--seat",
            "desk",
        ]
    )
    assert code == EXIT_CONFIG
    assert "interactive terminal" in capsys.readouterr().err
    assert not PAPER_LEDGER_PATH.exists()
    live = load_settings().model_copy(update={"mode": "live"})
    args = build_parser().parse_args(
        ["state", "ledger-rotate", "--equity-sol", "0.5", "--by", "human:ada", "--seat", "desk"]
    )
    assert ledger_rotate_verb(args, live) == EXIT_LIVE
    assert not PAPER_LEDGER_PATH.exists()


def test_cli_rotates_after_the_exact_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in list(__import__("os").environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)
    oc.init_key(Path("var") / "operator")
    store = LedgerStore(PAPER_LEDGER_PATH)
    try:
        store.set_meta("initial_equity_lamports", "10000000000")
    finally:
        store.close()
    phrase = rotate_phrase("0.5")
    monkeypatch.setattr("pumpgrok.cli.ledger_rotate._stdio_is_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": phrase)
    assert (
        main(
            [
                "state",
                "ledger-rotate",
                "--equity-sol",
                "0.5",
                "--by",
                "human:ada",
                "--seat",
                "desk",
            ]
        )
        == EXIT_OK
    )
    body = json.loads(capsys.readouterr().out)
    assert body["equity_lamports"] == 500_000_000
    assert Path(body["archive"]).is_file()
    fresh = LedgerStore(PAPER_LEDGER_PATH)
    try:
        assert fresh.get_meta("initial_equity_lamports") == "500000000"
    finally:
        fresh.close()
