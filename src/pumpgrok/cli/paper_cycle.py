"""``pumpgrok sniper place`` and ``pumpgrok exit``: one paper round trip.

Both verbs refuse live mode before any ledger write. Placement resolves
``exec.quote``, ``exec.simulate`` and ``exec.place`` through the seat's roster
grant, then sends once. ``--replay`` is required: the curve comes from a
verified dataset, not from a live RPC.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.errors import _say
from pumpgrok.cli.wiring import _repo_root
from pumpgrok.config.settings import Settings
from pumpgrok.core.approval_gate import ApprovalError
from pumpgrok.core.ids import CorrelationId, IdFactory, bind_correlation
from pumpgrok.core.side_effect import SideEffect
from pumpgrok.core.tool import Tool
from pumpgrok.execution import VerifiedReplay, verify_replay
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
from pumpgrok.tools import build_production_operator_registry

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


def sniper_place_verb(
    args: argparse.Namespace, settings: Settings, *, clock: Clock | None = None
) -> int:
    """Place one approved paper buy: quote, simulate, place, then stop."""
    refused = _refuse_live(settings, "sniper place")
    if refused is not None:
        return refused
    active = clock if clock is not None else WallClock()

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
    if args.cmd == "plan":
        return _exit_plan(args, settings, active)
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
