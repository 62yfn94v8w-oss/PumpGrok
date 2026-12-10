"""``pumpgrok approval``: operator-only human_buy and human_sell records.

An agent may run ``prepare``, which prints the phrase and the conversion and
writes nothing. ``record`` requires an interactive terminal, the operator
account that owns the operator key, and the exact desk phrase typed at the
prompt. A pipe, a mismatched line, an expired RISK CLEAR or a replay writes
nothing. The operator key is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx

from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.errors import UsageError, _say
from pumpgrok.cli.paper_cycle import build_market_book
from pumpgrok.config.settings import Settings
from pumpgrok.core.approval_gate import (
    ApprovalError,
    precheck_approval,
    record_desk_approval,
)
from pumpgrok.core.desk_phrase import (
    DeskApproval,
    DeskPhraseError,
    canonical_phrase,
    parse_desk_phrase,
)
from pumpgrok.core.ids import mint_approval_id
from pumpgrok.execution.market_quotes import MarketQuoteError
from pumpgrok.ledger import operator_choices as oc
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import Clock, WallClock, format_ts_utc
from pumpgrok.tools import ensure_paper_genesis

_KINDS = {"human_buy": "human_buy", "human_sell": "human_sell"}


def _stdio_is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _sol_usd(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    try:
        rate = Decimal(raw)
    except InvalidOperation as exc:
        raise UsageError(f"bad --sol-usd {raw!r}: want a positive decimal") from exc
    if not rate.is_finite() or rate <= 0:
        raise UsageError(f"bad --sol-usd {raw!r}: want a positive decimal")
    return rate


def _resolve_rate(args: argparse.Namespace, settings: Settings) -> Decimal | None:
    """Use ``--sol-usd`` when given. A ``$`` size otherwise takes a public SOL/USD quote."""
    rate = _sol_usd(getattr(args, "sol_usd", None))
    if rate is not None or not str(args.size).lstrip().startswith("$"):
        return rate
    try:
        return asyncio.run(_fetch_sol_usd(settings))
    except MarketQuoteError as exc:
        raise UsageError(
            "SOL/USD quote missing; pass --sol-usd or retry when the quote is live"
        ) from exc


async def _fetch_sol_usd(settings: Settings) -> Decimal:
    clock = WallClock()
    client = httpx.AsyncClient()
    try:
        book = build_market_book(settings, client, clock)
        return await book.sol_usd(clock.now())
    finally:
        await client.aclose()


def _parsed(
    args: argparse.Namespace, settings: Settings
) -> tuple[str, Decimal | None, DeskApproval]:
    rate = _resolve_rate(args, settings)
    phrase = canonical_phrase(args.ticket, args.mint, args.size, args.slippage)
    try:
        parsed = parse_desk_phrase(phrase, sol_usd=rate)
    except DeskPhraseError as exc:
        raise UsageError(str(exc)) from exc
    if args.kind == "human_buy" and parsed.size_lamports is None:
        raise UsageError("a buy approval is sized in USD or SOL")
    return phrase, rate, parsed


def _refuse_live(settings: Settings) -> int | None:
    if settings.effective_mode == "live":
        _say(sys.stderr, "refused: approval recording is paper-only")
        return EXIT_LIVE
    return None


def _prepare(args: argparse.Namespace, settings: Settings) -> int:
    refused = _refuse_live(settings)
    if refused is not None:
        return refused
    phrase, rate, parsed = _parsed(args, settings)
    body = {
        "phrase": phrase,
        "kind": args.kind,
        "ticket_id": parsed.ticket_id,
        "mint": parsed.mint,
        "size_lamports": parsed.size_lamports,
        "token_units": parsed.token_units,
        "max_slippage_bps": parsed.max_slippage_bps,
        "sol_usd": None if rate is None else str(rate),
        "recorded": False,
    }
    _say(sys.stdout, json.dumps(body))
    return EXIT_OK


def _record(args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None) -> int:
    refused = _refuse_live(settings)
    if refused is not None:
        return refused
    phrase, rate, parsed = _parsed(args, settings)
    active = clock if clock is not None else WallClock()
    now_epoch = active.now()
    now = datetime.fromtimestamp(now_epoch, UTC)
    ts_utc = format_ts_utc(now_epoch)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        ensure_paper_genesis(store, settings.risk)
        try:
            precheck_approval(
                store,
                ticket_id=args.ticket,
                mint=args.mint,
                kind=args.kind,
                now_epoch=now_epoch,
            )
        except ApprovalError as exc:
            _say(sys.stderr, str(exc))
            return EXIT_CONFIG
        if not _stdio_is_interactive():
            _say(
                sys.stderr,
                "refused: an interactive terminal is required; agents and pipes cannot "
                "record operator approvals",
            )
            return EXIT_CONFIG
        try:
            by = oc.writer_identity(oc.OPERATOR_DIR)
        except oc.OperatorChoiceError as exc:
            _say(sys.stderr, str(exc))
            return EXIT_CONFIG
        if parsed.size_lamports is not None:
            _say(
                sys.stdout,
                f"converts to {parsed.size_lamports} lamports"
                + (f" at SOL/USD {rate}" if rate is not None else ""),
            )
        typed = input(f"Type exactly '{phrase}' to record this choice: ")
        try:
            record = record_desk_approval(
                store,
                kind=args.kind,
                ticket_id=args.ticket,
                mint=args.mint,
                size=args.size,
                slippage=args.slippage,
                sol_usd=rate,
                now=now,
                now_epoch=now_epoch,
                by=by,
                typed=typed,
                approval_id=mint_approval_id(active),
                ts_utc=ts_utc,
                source="paper",
                correlation_id="desk",
            )
        except ApprovalError as exc:
            _say(sys.stderr, str(exc))
            return EXIT_CONFIG
    finally:
        store.close()
    _say(
        sys.stdout,
        json.dumps(
            {
                "ok": True,
                "id": record.id,
                "kind": record.kind,
                "ticket_id": record.ticket_id,
                "mint": record.mint,
                "size_lamports": record.size_lamports,
                "token_units": record.token_units,
                "max_slippage_bps": record.max_slippage_bps,
                "by": by,
            }
        ),
    )
    return EXIT_OK


def approval_verb(
    args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None
) -> int:
    """Run ``prepare`` (no write) or ``record`` (TTY, operator key, exact phrase)."""
    if args.cmd == "prepare":
        return _prepare(args, settings)
    return _record(args, settings, clock=clock)
