"""``pumpgrok state ledger-rotate``: archive the paper ledger and open a fresh genesis.

The operator must be at an interactive terminal, own the operator key, and
type the exact phrase. Live mode is refused before the prompt. The active
file is renamed into ``var/ledger-archive/`` and is never deleted.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation

from pumpgrok.cli.codes import EXIT_CONFIG, EXIT_LIVE, EXIT_OK
from pumpgrok.cli.errors import _say
from pumpgrok.cli.validators import _human_by, _utc_now
from pumpgrok.config.settings import Settings
from pumpgrok.core.units import sol_to_lamports
from pumpgrok.ledger import operator_choices as oc
from pumpgrok.ledger.rotate import LedgerRotateError, rotate_paper_ledger, rotate_phrase


def _stdio_is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _confirm(phrase: str) -> None:
    """Same gate as ``onboarding rpc``: a terminal, the operator account, the phrase."""
    if not _stdio_is_interactive():
        raise oc.OperatorChoiceError(
            "refused: an interactive terminal is required; agents and pipes cannot rotate "
            "the paper ledger"
        )
    oc.writer_identity(oc.OPERATOR_DIR)
    typed = input(f"Type exactly '{phrase}' to record this choice: ")
    if typed.strip() != phrase:
        raise oc.OperatorChoiceError("refused: confirmation did not match; nothing was recorded")


def ledger_rotate_verb(args: argparse.Namespace, settings: Settings) -> int:
    """Archive ``var/ledger.sqlite`` and start a ledger whose genesis is ``--equity-sol``."""
    if settings.effective_mode == "live":
        _say(sys.stderr, "refused: state ledger-rotate is paper-only")
        return EXIT_LIVE
    by = _human_by(args.by, "state ledger-rotate")
    if args.seat != "desk":
        _say(sys.stderr, "refused: state ledger-rotate --seat must be desk")
        return EXIT_CONFIG
    try:
        equity = Decimal(str(args.equity_sol))
    except InvalidOperation as exc:
        raise LedgerRotateError(
            f"refused: --equity-sol {args.equity_sol!r} is not a decimal SOL amount"
        ) from exc
    if not equity.is_finite() or equity <= 0:
        _say(sys.stderr, "refused: --equity-sol must be a positive number of SOL")
        return EXIT_CONFIG
    phrase = rotate_phrase(str(equity))
    try:
        _confirm(phrase)
        result = rotate_paper_ledger(
            equity_lamports=sol_to_lamports(equity),
            by=by,
            seat=args.seat,
            now=_utc_now(),
            mode=settings.effective_mode,
        )
    except (oc.OperatorChoiceError, LedgerRotateError) as exc:
        _say(sys.stderr, str(exc))
        return EXIT_CONFIG
    _say(sys.stdout, json.dumps(result))
    return EXIT_OK
