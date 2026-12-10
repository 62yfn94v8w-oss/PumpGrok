"""The one paper-equity base: the ledger genesis.

Config ``paper_equity_sol`` is what a new ledger is born with. After that,
balances, drawdown, the daily-loss halt and auto size all read
``initial_equity_lamports``. When the two differ the desk fails closed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH

_GENESIS_KEY = "initial_equity_lamports"
_ROTATE = "pumpgrok state ledger-rotate --equity-sol <sol> --by human:<name> --seat desk"


def read_genesis_lamports(path: Path | None = None) -> int | None:
    """The genesis row, or None when the ledger or the row is absent.

    Opens the file read-only and does not create it.
    """
    ledger = PAPER_LEDGER_PATH if path is None else path
    if not ledger.is_file():
        return None
    uri = f"{ledger.resolve().as_uri()}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (_GENESIS_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def genesis_unreadable(path: Path | None = None) -> bool:
    """True when the ledger file exists but its genesis row cannot be read."""
    ledger = PAPER_LEDGER_PATH if path is None else path
    if not ledger.is_file():
        return False
    uri = f"{ledger.resolve().as_uri()}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return True
    try:
        db.execute("SELECT value FROM meta WHERE key = ?", (_GENESIS_KEY,)).fetchone()
    except sqlite3.Error:
        return True
    else:
        return False
    finally:
        db.close()


def equity_mismatch(budget: RiskBudget, genesis: int | None) -> str | None:
    """A fail-closed message when config and the ledger genesis disagree.

    ``genesis is None`` means there is no row yet. That is not a mismatch.
    """
    if genesis is None:
        return None
    configured = budget.paper_equity_lamports
    if genesis == configured:
        return None
    return (
        "paper equity mismatch: config paper_equity_sol="
        f"{budget.paper_equity_sol} ({configured} lamports) "
        f"but ledger genesis initial_equity_lamports={genesis}. "
        "Sizing, drawdown and the daily-loss halt share one base, so this "
        f"desk will not trade. Start a fresh paper ledger with `{_ROTATE}` "
        "using the same SOL amount as paper_equity_sol."
    )


def equity_conflict(budget: RiskBudget, path: Path | None = None) -> str | None:
    """Mismatch message for a ledger path, including an unreadable file."""
    ledger = PAPER_LEDGER_PATH if path is None else path
    if genesis_unreadable(ledger):
        return (
            "paper equity mismatch: ledger genesis initial_equity_lamports "
            f"cannot be read from {ledger}. Refusing. "
            f"Start a fresh paper ledger with `{_ROTATE}`."
        )
    return equity_mismatch(budget, read_genesis_lamports(ledger))
