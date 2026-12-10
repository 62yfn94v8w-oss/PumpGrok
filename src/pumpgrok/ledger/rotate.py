"""Archive the paper ledger and open a fresh genesis. Nothing is deleted.

The active file is renamed into ``var/ledger-archive/``. A new ledger is
created at the same path with the chosen ``initial_equity_lamports``.

Carried forward, each with a provenance note: the latest operator tool-grant
and RPC ``ConfigChanged`` binding for every scope, and the latest autonomy
level. Those rows keep their original idempotency key and payload so
``var/operator/choices.jsonl`` stays bound.

Not carried: tickets, approvals, orders, fills, positions, marks, the halt,
the kill switch and promotion stages. They remain in the archive.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pumpgrok.ledger.autonomy import AUTONOMY_LEVELS
from pumpgrok.ledger.operator_choices import SCOPE_PREFIX
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import format_ts_utc

NOT_CARRIED: tuple[str, ...] = (
    "tickets",
    "approvals",
    "orders",
    "fills",
    "positions",
    "marks",
    "halt",
    "kill_switch",
    "promotion",
)


class LedgerRotateError(RuntimeError):
    """The rotate was refused before the active ledger moved."""


def rotate_phrase(amount: str) -> str:
    """The exact line the operator must type. ``amount`` is decimal SOL text."""
    return f"ledger-rotate {amount}"


def rotate_paper_ledger(
    *,
    equity_lamports: int,
    by: str,
    seat: str,
    now: datetime,
    ledger_path: Path | None = None,
    mode: str = "paper",
) -> dict[str, Any]:
    """Rename the current ledger aside and write a new genesis.

    The caller has already taken the interactive confirmation. Live mode and
    any seat other than ``desk`` are refused before a file moves.
    """
    if mode == "live":
        raise LedgerRotateError("refused: state ledger-rotate is paper-only")
    if seat != "desk":
        raise LedgerRotateError("refused: state ledger-rotate --seat must be desk")
    if equity_lamports <= 0:
        raise LedgerRotateError("refused: --equity-sol must be a positive number of SOL")
    path = PAPER_LEDGER_PATH if ledger_path is None else ledger_path
    lamports = equity_lamports
    archive: Path | None = None
    carried: list[dict[str, Any]] = []
    if path.exists():
        archive = _archive(path, now)
        carried = _rows_to_carry(_read_events(archive))
    _write_fresh(path, lamports, carried, archive=archive, by=by, now=now)
    return {
        "ok": True,
        "archive": str(archive) if archive is not None else None,
        "equity_lamports": lamports,
        "by": by,
        "seat": seat,
        "carried": [_carry_label(row) for row in carried],
        "not_carried": list(NOT_CARRIED),
    }


def _archive(path: Path, now: datetime) -> Path:
    """Checkpoint, then rename. Sidecars are renamed and never unlinked."""
    folder = path.parent / "ledger-archive"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = folder / f"ledger-{stamp}.sqlite"
    if dest.exists():
        dest = folder / f"ledger-{stamp}-{now.microsecond:06d}.sqlite"
    _checkpoint(path)
    os.replace(path, dest)
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(path) + suffix)
        if leftover.exists():
            os.replace(leftover, Path(str(dest) + suffix))
    if not dest.is_file():
        raise LedgerRotateError("refused: archive was not written; the ledger was not replaced")
    return dest


def _checkpoint(path: Path) -> None:
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()


def _read_events(path: Path) -> list[dict[str, Any]]:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        rows = db.execute(
            "SELECT ts_utc, source, correlation_id, idempotency_key, type, payload_json "
            "FROM events ORDER BY seq ASC"
        ).fetchall()
    finally:
        db.close()
    events: list[dict[str, Any]] = []
    for ts_utc, source, correlation_id, key, type_, payload_json in rows:
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        events.append(
            {
                "ts_utc": str(ts_utc),
                "source": str(source),
                "correlation_id": str(correlation_id),
                "idempotency_key": str(key),
                "type": str(type_),
                "payload": payload,
            }
        )
    return events


def _rows_to_carry(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Latest operator-choice binding per scope, then the latest autonomy row."""
    latest: dict[str, dict[str, Any]] = {}
    autonomy: dict[str, Any] | None = None
    for event in events:
        if event["type"] != "ConfigChanged":
            continue
        payload = event["payload"]
        keys = payload.get("keys_changed")
        if not isinstance(keys, list):
            continue
        if len(keys) == 1 and isinstance(keys[0], str) and keys[0].startswith(SCOPE_PREFIX):
            latest[keys[0]] = event
            continue
        if "autonomy_level" in keys and _autonomy_ok(payload):
            autonomy = event
    carried = list(latest.values())
    if autonomy is not None:
        carried.append(autonomy)
    return carried


def _autonomy_ok(payload: dict[str, Any]) -> bool:
    return payload.get("new_hash") in AUTONOMY_LEVELS and str(payload.get("by") or "").startswith(
        "human:"
    )


def _carry_label(row: dict[str, Any]) -> str:
    keys = row["payload"].get("keys_changed")
    if isinstance(keys, list) and keys:
        return str(keys[0])
    return "config"


def _write_fresh(
    path: Path,
    lamports: int,
    carried: list[dict[str, Any]],
    *,
    archive: Path | None,
    by: str,
    now: datetime,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    store = LedgerStore(path)
    try:
        store.set_meta("initial_equity_lamports", str(lamports))
        ts = format_ts_utc(now.timestamp())
        archive_name = archive.name if archive is not None else "none"
        rows: list[dict[str, Any]] = [dict(event) for event in carried]
        rows.append(
            _note(
                ts,
                f"ledger-rotate|genesis|{lamports}|{ts}",
                (
                    f"ledger-rotate genesis equity_lamports={lamports} by={by} "
                    f"archive={archive_name} carried={len(carried)} "
                    f"not_carried={','.join(NOT_CARRIED)}"
                ),
            )
        )
        for event in carried:
            label = _carry_label(event)
            rows.append(
                _note(
                    ts,
                    f"ledger-rotate|provenance|{label}|{event['idempotency_key']}",
                    (
                        f"ledger-rotate carried keys={label} "
                        f"idempotency_key={event['idempotency_key']} "
                        f"from={archive_name} by={by}"
                    ),
                )
            )
        store.append_batch(rows)
    finally:
        store.close()


def _note(ts_utc: str, idempotency_key: str, text: str) -> dict[str, Any]:
    return {
        "ts_utc": ts_utc,
        "source": "manual",
        "correlation_id": "operator",
        "idempotency_key": idempotency_key,
        "type": "JournalNote",
        "payload": {
            "source": "manual",
            "seat": "desk",
            "note_kind": "note",
            "text": text,
            "refs": [],
        },
    }
