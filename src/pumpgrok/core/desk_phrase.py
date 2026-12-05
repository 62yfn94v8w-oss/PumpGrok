"""Desk operator approval phrase (constitution clause 2).

The line the operator types is::

    APPROVE SOL-YYYYMMDD-NNN <mint> $3.84 max slippage 3%

USD (``$3.84``) or SOL (``0.02 SOL``) sizes and a percent slippage are
accepted. A sell may also name token units (``1500 UNITS``). Conversion to
lamports and basis points happens once, with ``Decimal`` half-up rounding.
A near-match is not an approval.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from pumpgrok.core.approvals import TICKET_RE
from pumpgrok.core.units import LAMPORTS_PER_SOL, sol_to_lamports

_BASE58 = frozenset("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")
_USD_RE = re.compile(r"^\$(?P<usd>[0-9]+(?:\.[0-9]+)?)$")
_SOL_RE = re.compile(r"^(?P<sol>[0-9]+(?:\.[0-9]+)?) SOL$")
_UNITS_RE = re.compile(r"^(?P<units>[1-9][0-9]*) UNITS$")
_SLIP_RE = re.compile(r"^(?P<pct>[0-9]+(?:\.[0-9]+)?)%$")
_PREFIX = "APPROVE "


class DeskPhraseError(ValueError):
    """The phrase is not the desk form, or the conversion is not exact."""


@dataclass(frozen=True)
class DeskApproval:
    """One parsed desk phrase, already converted to ledger units."""

    ticket_id: str
    mint: str
    size_lamports: int | None
    token_units: int | None
    max_slippage_bps: int
    phrase: str

    @property
    def sized_in_units(self) -> bool:
        return self.token_units is not None


def canonical_phrase(ticket_id: str, mint: str, size: str, slippage: str) -> str:
    """The exact line the operator must type for this prepared request."""
    return f"{_PREFIX}{ticket_id} {mint} {size} max slippage {slippage}"


def parse_desk_phrase(
    phrase: str,
    *,
    sol_usd: Decimal | None = None,
) -> DeskApproval:
    """Parse one desk phrase. ``sol_usd`` is required for a ``$`` size.

    SOL/USD is the prepared rate, not a quote: ``lamports = round_half_up(usd /
    sol_usd * 1e9)``. SOL sizes use :func:`sol_to_lamports`. Percent becomes
    basis points (``3%`` is 300). Any other shape raises :class:`DeskPhraseError`.
    """
    parts = phrase.split(" ")
    marker = _marker(parts)
    if parts[0] != "APPROVE" or marker is None:
        raise DeskPhraseError(
            "bad approval phrase: want `APPROVE <ticket> <mint> <size> max slippage <pct>%`"
        )
    ticket_id, mint = parts[1], parts[2]
    size_text = " ".join(parts[3:marker])
    slippage_text = " ".join(parts[marker + 2 :])
    if not TICKET_RE.fullmatch(ticket_id):
        raise DeskPhraseError(f"bad approval phrase ticket {ticket_id!r}: want SOL-YYYYMMDD-NNN")
    _check_mint(mint)
    size_lamports, token_units = _convert_size(size_text, sol_usd)
    slippage_bps = _convert_slippage(slippage_text)
    return DeskApproval(
        ticket_id=ticket_id,
        mint=mint,
        size_lamports=size_lamports,
        token_units=token_units,
        max_slippage_bps=slippage_bps,
        phrase=phrase,
    )


def _marker(parts: list[str]) -> int | None:
    """Index of ``max`` in ``max slippage``, or None when the tail is not that pair."""
    for index in range(3, len(parts) - 1):
        if parts[index] == "max" and parts[index + 1] == "slippage":
            return index
    return None


def _check_mint(mint: str) -> None:
    if not 32 <= len(mint) <= 44 or any(char not in _BASE58 for char in mint):
        raise DeskPhraseError("bad approval phrase mint: want 32-44 base58 characters")


def _convert_size(size_text: str, sol_usd: Decimal | None) -> tuple[int | None, int | None]:
    usd = _USD_RE.fullmatch(size_text)
    if usd is not None:
        if sol_usd is None:
            raise DeskPhraseError("USD size needs a SOL/USD rate")
        return _usd_to_lamports(usd.group("usd"), sol_usd), None
    sol = _SOL_RE.fullmatch(size_text)
    if sol is not None:
        return _sol_size(sol.group("sol")), None
    units = _UNITS_RE.fullmatch(size_text)
    if units is not None:
        return None, int(units.group("units"))
    raise DeskPhraseError("bad approval size: want $<usd>, <sol> SOL, or <units> UNITS")


def _sol_size(raw: str) -> int:
    try:
        size = Decimal(raw)
    except InvalidOperation as exc:
        raise DeskPhraseError(f"bad SOL size {raw!r}") from exc
    if not size.is_finite() or size <= 0:
        raise DeskPhraseError(f"bad SOL size {raw!r}: want a positive number")
    return sol_to_lamports(size)


def _usd_to_lamports(raw: str, sol_usd: Decimal) -> int:
    if not sol_usd.is_finite() or sol_usd <= 0:
        raise DeskPhraseError("SOL/USD rate must be a positive finite number")
    try:
        usd = Decimal(raw)
    except InvalidOperation as exc:
        raise DeskPhraseError(f"bad USD size {raw!r}") from exc
    if not usd.is_finite() or usd <= 0:
        raise DeskPhraseError(f"bad USD size {raw!r}: want a positive number")
    lamports = (usd * LAMPORTS_PER_SOL / sol_usd).to_integral_value(rounding="ROUND_HALF_UP")
    if lamports <= 0:
        raise DeskPhraseError("USD size converts to zero lamports")
    return int(lamports)


def _convert_slippage(raw: str) -> int:
    match = _SLIP_RE.fullmatch(raw)
    if match is None:
        raise DeskPhraseError(f"bad slippage {raw!r}: want a percent such as 3%")
    try:
        pct = Decimal(match.group("pct"))
    except InvalidOperation as exc:
        raise DeskPhraseError(f"bad slippage {raw!r}") from exc
    if not pct.is_finite() or pct < 0:
        raise DeskPhraseError(f"bad slippage {raw!r}: want 0-100 percent")
    bps = (pct * 100).to_integral_value(rounding="ROUND_HALF_UP")
    if bps != pct * 100 or not 1 <= int(bps) <= 10_000:
        raise DeskPhraseError(f"bad slippage {raw!r}: want 0.01% to 100% in whole basis points")
    return int(bps)
