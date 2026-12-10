"""``pumpgrok sniper place`` and ``pumpgrok exit``: one paper round trip.

Both verbs refuse live mode before any ledger write. ``--replay`` prices from
a verified dataset. ``--live`` prices from a public quote and still sends
nothing. Placement on the replay path resolves ``exec.quote``,
``exec.simulate`` and ``exec.place`` once.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx

from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.errors import _say
from pumpgrok.cli.wiring import _repo_root
from pumpgrok.config.settings import Settings
from pumpgrok.core.approval_gate import ApprovalError, active_approval
from pumpgrok.core.ids import CorrelationId, IdFactory, bind_correlation
from pumpgrok.core.side_effect import SideEffect
from pumpgrok.core.tool import Tool
from pumpgrok.execution import VerifiedReplay, verify_replay
from pumpgrok.execution.market_paper import (
    monitor_loop,
    place_market_buy,
    place_market_sell,
    plan_market,
    record_risk_verdict,
    run_auto_entry,
)
from pumpgrok.execution.market_quotes import HttpQuoteBook, MarketQuoteBook, MarketQuoteError
from pumpgrok.execution.paper_roundtrip import (
    UNKNOWN_RESULT,
    PaperPathError,
    place_approved_buy,
    place_rule_sell,
    plan_exit,
)
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import Clock, WallClock
from pumpgrok.replay.rng import make_rng
from pumpgrok.tools import build_production_operator_registry, ensure_paper_genesis

_SNIPER = "bot-04-sniper"
_EXIT = "bot-06-exit"


def _refuse_live(settings: Settings, verb: str) -> int | None:
    if settings.effective_mode == "live":
        _say(sys.stderr, f"refused: {verb} is paper-only")
        return EXIT_LIVE
    return None


def _print(result: dict[str, object]) -> int:
    _say(sys.stdout, json.dumps(result))
    if result.get("report") == UNKNOWN_RESULT:
        _say(sys.stderr, UNKNOWN_RESULT)
        return EXIT_CONFIG
    if result.get("ok") is True:
        return EXIT_OK
    _say(sys.stderr, f"{result.get('side')} {result.get('status')}: {result.get('report')}")
    return EXIT_CONFIG


async def _tools(
    settings: Settings,
    clock: Clock,
    replay_dir: str,
    seat: str,
) -> tuple[Tool, Tool, Tool, httpx.AsyncClient, VerifiedReplay]:
    replay = verify_replay(replay_dir, clock)
    reg, manifests, client = build_production_operator_registry(
        data_dir=Path("var") / "desk",
        repo_root=_repo_root(),
        settings=settings,
        ledger_path=PAPER_LEDGER_PATH,
        replay=replay,
        clock=clock,
        p_drop=0.0,
        seed=settings.replay.seed,
    )
    ids = IdFactory(clock, make_rng(settings.replay.seed))
    with bind_correlation(CorrelationId.new(ids)):
        bot = manifests[seat]
        quote = reg.find("exec.quote", max_side_effect=SideEffect.PAPER_WRITE, bot=bot)
        simulate = reg.find("exec.simulate", max_side_effect=SideEffect.PAPER_WRITE, bot=bot)
        place = reg.find("exec.place", max_side_effect=SideEffect.PAPER_WRITE, bot=bot)
    return quote, simulate, place, client, replay


def build_market_book(settings: Settings, client: httpx.AsyncClient, clock: Clock) -> HttpQuoteBook:
    """Public quote book. Tests replace this. A configured RPC pool is used for reads."""
    return HttpQuoteBook(
        client,
        clock,
        quote_url=settings.jupiter.quote_url,
        max_age_s=settings.paper.quote_max_age_s,
        use_rpc=bool(settings.rpc.endpoints),
        rpc_endpoints=tuple(settings.rpc.endpoints),
        rpc_api_key=settings.rpc.api_key,
        api_key_hosts=settings.rpc.key_hosts(),
        rng_seed=settings.replay.seed,
    )


def sniper_place_verb(
    args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None
) -> int:
    """Place one approved paper buy: quote, simulate, place, then stop."""
    refused = _refuse_live(settings, "sniper place")
    if refused is not None:
        return refused
    active = clock if clock is not None else WallClock()
    if getattr(args, "live", False):
        return _sniper_live(args, settings, active)

    async def run() -> int:
        quote, simulate, place, client, _replay = await _tools(
            settings, active, args.replay, _SNIPER
        )
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(active, make_rng(settings.replay.seed))
        try:
            result = await place_approved_buy(
                quote_tool=quote,
                simulate_tool=simulate,
                place_tool=place,
                store=store,
                budget=settings.risk,
                clock=active,
                ticket_id=args.ticket,
                decision_id=ids.ulid(),
                correlation_id=ids.ulid(),
            )
        finally:
            store.close()
            await client.aclose()
        return _print(result)

    try:
        return asyncio.run(run())
    except (ApprovalError, PaperPathError) as exc:
        _say(sys.stderr, str(exc))
        return EXIT_CONFIG


def exit_verb(args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None) -> int:
    """Plan or place one paper exit sell. ``plan`` writes nothing."""
    refused = _refuse_live(settings, f"exit {args.cmd}")
    if refused is not None:
        return refused
    active = clock if clock is not None else WallClock()
    if args.cmd == "monitor":
        return _exit_monitor(args, settings, active)
    if args.cmd == "plan" and getattr(args, "live", False):
        return _exit_plan_market(args, settings, active)
    if args.cmd == "plan":
        return _exit_plan(args, settings, active)
    if getattr(args, "live", False):
        return _exit_place_live(args, settings, active)
    return _exit_place(args, settings, active)


def _exit_plan(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    replay = verify_replay(args.replay, clock)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        plan = asyncio.run(
            plan_exit(
                store=store,
                curves=replay.curves,
                clock=clock,
                budget=settings.risk,
                exits=settings.exits,
                ticket_id=args.ticket,
            )
        )
    finally:
        store.close()
    if plan is None:
        _say(sys.stdout, json.dumps({"ok": True, "status": "hold", "ticket_id": args.ticket}))
        return EXIT_OK
    _say(
        sys.stdout,
        json.dumps(
            {
                "ok": True,
                "status": "planned",
                "ticket_id": plan.ticket_id,
                "mint": plan.mint,
                "rule": plan.reason,
                "token_units": plan.token_units,
                "recorded": False,
            }
        ),
    )
    return EXIT_OK


def _exit_place(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    async def run() -> int:
        quote, simulate, place, client, replay = await _tools(settings, clock, args.replay, _EXIT)
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(clock, make_rng(settings.replay.seed))
        try:
            result = await place_rule_sell(
                quote_tool=quote,
                simulate_tool=simulate,
                place_tool=place,
                store=store,
                curves=replay.curves,
                clock=clock,
                budget=settings.risk,
                exits=settings.exits,
                ticket_id=args.ticket,
                decision_id=ids.ulid(),
                correlation_id=ids.ulid(),
            )
        finally:
            store.close()
            await client.aclose()
        return _print(result)

    try:
        return asyncio.run(run())
    except (ApprovalError, PaperPathError) as exc:
        _say(sys.stderr, str(exc))
        return EXIT_CONFIG


def paper_auto_verb(
    args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None
) -> int:
    """One auto paper buy. Refuses live mode and a missing opt-in before any order."""
    refused = _refuse_live(settings, "paper auto")
    if refused is not None:
        return refused
    active = clock if clock is not None else WallClock()
    return _run_live(_auto(args, settings, active))


def risk_verdict_verb(
    args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None
) -> int:
    """Append one RISK verdict. The note seat is the risk seat."""
    refused = _refuse_live(settings, "risk verdict")
    if refused is not None:
        return refused
    active = clock if clock is not None else WallClock()
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        ensure_paper_genesis(store, settings.risk)
        try:
            result = record_risk_verdict(
                store,
                ticket_id=args.ticket,
                mint=args.mint,
                verdict=args.verdict,
                clock=active,
            )
        except (ApprovalError, PaperPathError) as exc:
            _say(sys.stderr, str(exc))
            return EXIT_CONFIG
    finally:
        store.close()
    _say(sys.stdout, json.dumps(result))
    return EXIT_OK


async def _auto(args: argparse.Namespace, settings: Settings, clock: Clock) -> dict[str, object]:
    book, client = _open_book(settings, clock)
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    ids = IdFactory(clock, make_rng(settings.replay.seed))
    try:
        ensure_paper_genesis(store, settings.risk)
        return await run_auto_entry(
            book=book,
            store=store,
            settings=settings,
            clock=clock,
            ticket_id=args.ticket,
            decision_id=ids.ulid(),
            correlation_id=ids.ulid(),
        )
    finally:
        store.close()
        await client.aclose()


def _sniper_live(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    async def run() -> dict[str, object]:
        book, client = _open_book(settings, clock)
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(clock, make_rng(settings.replay.seed))
        try:
            ensure_paper_genesis(store, settings.risk)
            approval = active_approval(
                store,
                ticket_id=args.ticket,
                kind="human_buy",
                mint=_approval_mint(store, args.ticket, "human_buy"),
                now_epoch=clock.now(),
            )
            return await place_market_buy(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=args.ticket,
                approval=approval,
                decision_id=ids.ulid(),
                correlation_id=ids.ulid(),
            )
        finally:
            store.close()
            await client.aclose()

    return _run_live(run())


def _exit_plan_market(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    async def run() -> dict[str, object] | None:
        book, client = _open_book(settings, clock)
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        try:
            return await plan_market(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=args.ticket,
            )
        finally:
            store.close()
            await client.aclose()

    try:
        plan = asyncio.run(run())
    except (ApprovalError, PaperPathError, MarketQuoteError) as exc:
        _say(sys.stderr, str(exc))
        return EXIT_CONFIG
    if plan is None or plan.get("status") == "hold":
        _say(sys.stdout, json.dumps({"ok": True, "status": "hold", "ticket_id": args.ticket}))
        return EXIT_OK
    _say(sys.stdout, json.dumps(plan))
    return EXIT_OK


def _exit_place_live(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    async def run() -> dict[str, object]:
        book, client = _open_book(settings, clock)
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(clock, make_rng(settings.replay.seed))
        try:
            ensure_paper_genesis(store, settings.risk)
            plan = await plan_market(
                book=book, store=store, settings=settings, clock=clock, ticket_id=args.ticket
            )
            if plan is None or plan.get("status") == "hold":
                return {
                    "ok": True,
                    "status": "hold",
                    "ticket_id": args.ticket,
                    "side": "sell",
                    "report": None,
                }
            approval = active_approval(
                store,
                ticket_id=args.ticket,
                kind="human_sell",
                mint=str(plan["mint"]),
                now_epoch=clock.now(),
            )
            return await place_market_sell(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=args.ticket,
                approval=approval,
                decision_id=ids.ulid(),
                correlation_id=ids.ulid(),
                rule=str(plan["rule"]),
                token_units=int(str(plan["token_units"])),
            )
        finally:
            store.close()
            await client.aclose()

    return _run_live(run())


def _exit_monitor(args: argparse.Namespace, settings: Settings, clock: Clock) -> int:
    async def run() -> dict[str, object]:
        book, client = _open_book(settings, clock)
        store = LedgerStore(str(PAPER_LEDGER_PATH))
        ids = IdFactory(clock, make_rng(settings.replay.seed))
        try:
            ensure_paper_genesis(store, settings.risk)
            return await monitor_loop(
                book=book,
                store=store,
                settings=settings,
                clock=clock,
                ticket_id=args.ticket,
                new_decision_id=ids.ulid,
                correlation_id=ids.ulid(),
                once=bool(args.once),
            )
        finally:
            store.close()
            await client.aclose()

    return _run_live(run())


def _open_book(settings: Settings, clock: Clock) -> tuple[MarketQuoteBook, httpx.AsyncClient]:
    client = httpx.AsyncClient()
    return build_market_book(settings, client, clock), client


def _run_live(awaitable: Any) -> int:
    try:
        result = asyncio.run(awaitable)
    except (ApprovalError, PaperPathError, MarketQuoteError) as exc:
        _say(sys.stderr, str(exc))
        return EXIT_CONFIG
    return _print(result)


def _approval_mint(store: LedgerStore, ticket_id: str, kind: str) -> str:
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("ticket_id") == ticket_id
            and payload.get("kind") == kind
            and not payload.get("consumed")
        ):
            return str(payload.get("mint") or "")
    raise ApprovalError("approval_missing", "no approval mint for this ticket")
