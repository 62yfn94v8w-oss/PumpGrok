"""Record one human trade approval from the desk phrase.

The operator CLI is the only caller. It asks for the phrase on a TTY after
this module has checked the ticket, the RISK CLEAR window and replay. A
mismatch, an expired CLEAR or a second approval for the same ticket and kind
writes nothing.

RISK CLEAR freshness is 300 seconds (five minutes) measured from the latest
``JournalNote`` ``RISK verdict=CLEAR mint=<mint> ticket=<ticket>``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pumpgrok.core.approvals import ApprovalRecord, record_human_approval
from pumpgrok.core.desk_phrase import DeskPhraseError, canonical_phrase, parse_desk_phrase
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import parse_ts_utc

#: Five minutes. An approval is live only while the latest RISK CLEAR for the
#: ticket is still inside this window.
RISK_CLEAR_FRESHNESS_S = 300.0

_DEAD_TICKET = frozenset({"EXPIRED", "CANCELLED", "REJECTED", "KILLED"})
VERDICT_WORDS = ("CLEAR", "CONDITIONAL", "KILL", "BLIND")


def risk_verdict_text(verdict: str, mint: str, ticket_id: str) -> str:
    """The ledger line ``approval`` and auto-paper match exactly."""
    return f"RISK verdict={verdict} mint={mint} ticket={ticket_id}"


Kind = Literal["human_buy", "human_sell"]


class ApprovalError(ValueError):
    """The approval was refused. Nothing was written."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def precheck_approval(
    store: LedgerStore,
    *,
    ticket_id: str,
    mint: str,
    kind: Kind,
    now_epoch: float,
) -> None:
    """Ticket, RISK CLEAR window and replay, before the operator is prompted."""
    _require_ticket(store, ticket_id, mint)
    _require_fresh(store, ticket_id, mint, now_epoch)
    _require_first(store, ticket_id, kind)


def record_desk_approval(
    store: LedgerStore,
    *,
    kind: Kind,
    ticket_id: str,
    mint: str,
    size: str,
    slippage: str,
    sol_usd: Decimal | None,
    now: datetime,
    now_epoch: float,
    by: str,
    typed: str,
    approval_id: str,
    ts_utc: str,
    source: str,
    correlation_id: str,
) -> ApprovalRecord:
    """Persist one unconsumed approval when ``typed`` is the exact desk phrase.

    ``typed`` is the line read from the operator terminal. It is compared
    token for token with the phrase built from the prepared request. Callers
    that have not collected that line from a TTY must not call this function.
    """
    phrase = canonical_phrase(ticket_id, mint, size, slippage)
    if typed.strip() != phrase:
        raise ApprovalError("approval_mismatch", "confirmation did not match; nothing was recorded")
    try:
        parsed = parse_desk_phrase(phrase, sol_usd=sol_usd)
    except DeskPhraseError as exc:
        raise ApprovalError("approval_mismatch", str(exc)) from exc
    if kind == "human_buy" and parsed.size_lamports is None:
        raise ApprovalError("approval_mismatch", "a buy approval is sized in USD or SOL")
    _require_ticket(store, ticket_id, mint)
    _require_fresh(store, ticket_id, mint, now_epoch)
    _require_first(store, ticket_id, kind)
    record = ApprovalRecord(
        id=approval_id,
        kind=kind,
        ticket_id=parsed.ticket_id,
        mint=parsed.mint,
        size_lamports=parsed.size_lamports,
        token_units=parsed.token_units,
        max_slippage_bps=parsed.max_slippage_bps,
        approved_by=by,
        raw_message=phrase,
        at=now,
    )
    record_human_approval(
        store,
        record,
        ts_utc=ts_utc,
        source=source,
        correlation_id=correlation_id,
    )
    _journal(
        store,
        ts_utc=ts_utc,
        source=source,
        correlation_id=correlation_id,
        idempotency_key=f"journal|approval|{record.id}",
        seat="desk",
        text=(
            f"approval recorded kind={kind} ticket={ticket_id} mint={mint} "
            f"size_lamports={parsed.size_lamports or 0} "
            f"token_units={parsed.token_units or 0} "
            f"slippage_bps={parsed.max_slippage_bps}"
        ),
        refs=[ticket_id],
    )
    return record


def active_approval(
    store: LedgerStore,
    *,
    ticket_id: str,
    kind: Kind,
    mint: str,
    now_epoch: float,
) -> ApprovalRecord:
    """The one unconsumed approval for this ticket and kind, still inside the CLEAR window."""
    _require_fresh(store, ticket_id, mint, now_epoch)
    matches = [
        record
        for record in _unconsumed(store)
        if record.kind == kind and record.ticket_id == ticket_id and record.mint == mint
    ]
    if len(matches) != 1:
        raise ApprovalError("approval_missing", "no single unconsumed approval for this ticket")
    return matches[0]


def require_ticket_mint(store: LedgerStore, ticket_id: str, mint: str) -> None:
    """The latest ticket note must still be open and must name ``mint``."""
    _require_ticket(store, ticket_id, mint)


def _require_ticket(store: LedgerStore, ticket_id: str, mint: str) -> None:
    notes = _ticket_notes(store, ticket_id)
    if not notes:
        raise ApprovalError("ticket_missing", f"no ticket {ticket_id}")
    text = str(notes[-1]["payload"].get("text", ""))
    tokens = text.split()
    if any(token in _DEAD_TICKET for token in tokens):
        raise ApprovalError("ticket_expired", f"ticket {ticket_id} is expired")
    if mint not in tokens:
        raise ApprovalError("approval_mismatch", "ticket mint does not match the approval")


def _require_fresh(store: LedgerStore, ticket_id: str, mint: str, now_epoch: float) -> None:
    cleared = _clear_epoch(store, ticket_id, mint)
    if cleared is None:
        raise ApprovalError("risk_clear_missing", "no RISK CLEAR for this ticket")
    age = now_epoch - cleared
    if age < 0 or age > RISK_CLEAR_FRESHNESS_S:
        raise ApprovalError(
            "approval_expired",
            "RISK CLEAR is outside the 300s freshness window",
        )


def _require_first(store: LedgerStore, ticket_id: str, kind: str) -> None:
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("ticket_id") == ticket_id and payload.get("kind") == kind:
            raise ApprovalError("approval_replay", "this ticket and kind were already approved")


def _clear_epoch(store: LedgerStore, ticket_id: str, mint: str) -> float | None:
    latest: float | None = None
    wanted = risk_verdict_text("CLEAR", mint, ticket_id)
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "verdict":
            continue
        if str(payload.get("text", "")) != wanted:
            continue
        latest = parse_ts_utc(str(event["ts_utc"]))
    return latest


def _ticket_notes(store: LedgerStore, ticket_id: str) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "ticket":
            continue
        refs = payload.get("refs")
        if isinstance(refs, list) and ticket_id in refs:
            notes.append(event)
    return notes


def _unconsumed(store: LedgerStore) -> list[ApprovalRecord]:
    latest: dict[str, dict[str, Any]] = {}
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("id"):
            latest[str(payload["id"])] = payload
    records: list[ApprovalRecord] = []
    for approval_id, payload in latest.items():
        if bool(payload.get("consumed", False)):
            continue
        try:
            records.append(
                ApprovalRecord(
                    id=approval_id,
                    kind=payload.get("kind", ""),
                    ticket_id=payload.get("ticket_id") or None,
                    mint=payload.get("mint") or None,
                    size_lamports=payload.get("size_lamports") or None,
                    token_units=payload.get("token_units") or None,
                    max_slippage_bps=payload.get("max_slippage_bps") or None,
                    exit_rule_id=payload.get("exit_rule_id") or None,
                    approved_by=str(payload.get("approved_by", "")),
                    raw_message=str(payload.get("raw_message", "")),
                    at=datetime.fromisoformat(str(payload.get("at", ""))),
                    consumed=False,
                )
            )
        except ValueError:
            continue
    return records


def _journal(
    store: LedgerStore,
    *,
    ts_utc: str,
    source: str,
    correlation_id: str,
    idempotency_key: str,
    seat: str,
    text: str,
    refs: list[str],
) -> None:
    store.append(
        ts_utc=ts_utc,
        source=source,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        type="JournalNote",
        payload={
            "source": source,
            "seat": seat,
            "note_kind": "note",
            "text": text,
            "refs": refs,
        },
    )
