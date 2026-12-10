"""Live paper quotes from keyless public sources. No order is submitted.

A fill needs a Jupiter order quote (out amount and price impact) plus a market
price and liquidity from DexScreener or GeckoTerminal, and a SOL/USD price.
An explicit market timestamp older than the configured window is stale. A
missing price, impact, size or liquidity is a refusal. Nothing here calls a
swap execute, build or submit URL, and nothing logs a URL or a header.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from pumpgrok.core.errors import DataStale
from pumpgrok.core.tool import RetryPolicy
from pumpgrok.core.units import LAMPORTS_PER_SOL
from pumpgrok.execution.paper_roundtrip import WSOL_MINT
from pumpgrok.replay.clock import Clock
from pumpgrok.replay.rng import make_rng
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

logger = logging.getLogger(__name__)

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6
DEXSCREENER_URL = "https://api.dexscreener.com/latest/dex/tokens/"
GECKO_URL = "https://api.geckoterminal.com/api/v2/networks/solana/tokens/"
COINGECKO_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"
_FORBIDDEN_QUOTE_TAILS = ("/execute", "/build", "/submit")
_RPC_RETRY = RetryPolicy(attempts=2, base_s=0.0, max_s=0.0)


class MarketQuoteError(RuntimeError):
    """A live paper quote is missing or stale. No price was guessed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MarketSnap:
    """One public market observation. ``updated_at`` None means observed at fetch."""

    source: str
    price_native: Decimal | None
    price_usd: Decimal | None
    liquidity_usd: Decimal
    decimals: int | None
    updated_at: float | None


@dataclass(frozen=True)
class MarketMark:
    """A fresh quote the paper fill may use. Money is int; ratios are Decimal."""

    mint: str
    source: str
    fetched_at: float
    max_age_s: float
    sol_usd: Decimal
    price_lamports_per_base: Decimal
    liquidity_usd: Decimal
    decimals: int
    in_amount: int
    out_amount: int
    price_impact_ratio: Decimal
    other_amount_threshold: int
    quote_id: str
    route: tuple[str, ...] = ()

    def require_fresh(self, now: float) -> None:
        age = now - self.fetched_at
        if age < 0 or age > self.max_age_s:
            raise MarketQuoteError("quote_stale", "quote is outside the freshness window")


class MarketQuoteBook(Protocol):
    """The paper path's quote source. Tests supply a scripted book."""

    async def sol_usd(self, now: float) -> Decimal: ...

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> MarketMark: ...

    async def sell(
        self, mint: str, token_units: int, slippage_bps: int, now: float
    ) -> MarketMark: ...

    async def mark(self, mint: str, now: float) -> MarketMark: ...


class MintReader(Protocol):
    async def call(self, method: str, params: list[Any]) -> Any: ...


def require_quote_url(url: str) -> str:
    """Refuse an execute, build or submit URL. The quote URL itself is not logged."""
    path = urlsplit(url).path.rstrip("/").lower()
    if any(path.endswith(tail) for tail in _FORBIDDEN_QUOTE_TAILS):
        raise MarketQuoteError("quote_refused", "quote url is not a quote endpoint")
    return url


_IN_KEYS = ("inAmount", "inputAmount", "amountIn")
_OUT_KEYS = ("outAmount", "outputAmount", "amountOut", "size")
_IMPACT_POINTS = ("priceImpact", "price_impact")
_IMPACT_PCT = ("priceImpactPct", "price_impact_pct")


def _has_amount(body: Mapping[str, Any], keys: tuple[str, ...]) -> bool:
    return any(body.get(key) not in (None, "") for key in keys)


def _unwrap_quote(body: Mapping[str, Any]) -> Mapping[str, Any]:
    """Flat v2 ``/order``, flat v1 ``/quote``, or one nested ``quote``/``order``/``data`` object."""
    if _has_amount(body, _IN_KEYS) or _has_amount(body, _OUT_KEYS):
        return body
    for key in ("quote", "order"):
        inner = body.get(key)
        if isinstance(inner, Mapping) and _has_amount(inner, _IN_KEYS + _OUT_KEYS):
            return inner
    data = body.get("data")
    if isinstance(data, list):
        for item in data:
            if isinstance(item, Mapping) and _has_amount(item, _IN_KEYS + _OUT_KEYS):
                return item
    if isinstance(data, Mapping) and _has_amount(data, _IN_KEYS + _OUT_KEYS):
        return data
    return body


def _first_present(body: Mapping[str, Any], keys: tuple[str, ...]) -> object:
    for key in keys:
        if key in body and body.get(key) not in (None, ""):
            return body.get(key)
    raise KeyError(keys[0])


def _whole_amount(value: object) -> int:
    """Integer base units. Bools and fractional numbers are refused."""
    if isinstance(value, bool):
        raise ValueError("amount is not an integer")
    if isinstance(value, int):
        return value
    number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError("amount is not a whole number")
    return int(number)


def _hop_label(hop: Mapping[str, Any]) -> str:
    info = hop.get("swapInfo")
    if isinstance(info, Mapping):
        label = str(info.get("label") or info.get("name") or "")
        if label:
            return label
    return str(hop.get("label") or hop.get("name") or "")


def _route_labels(body: Mapping[str, Any]) -> tuple[str, ...]:
    plan = body.get("routePlan")
    if not isinstance(plan, list):
        plan = body.get("marketInfos")
    if not isinstance(plan, list):
        return ()
    labels: list[str] = []
    for hop in plan:
        if not isinstance(hop, Mapping):
            continue
        label = _hop_label(hop)
        if label:
            labels.append(label[:32])
    return tuple(labels)


def _optional_number(body: Mapping[str, Any], keys: tuple[str, ...]) -> Decimal | None:
    for key in keys:
        if key not in body:
            continue
        value = body.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, Decimal):
            return value if value.is_finite() else None
        text = str(value).strip()
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            number = Decimal(text)
        except (InvalidOperation, ValueError):
            return None
        return number if number.is_finite() else None
    return None


def _impact_ratio(body: Mapping[str, Any]) -> Decimal | None:
    """Ratio, or None when the response carries no usable impact.

    ``priceImpact`` is percentage points (``1.87`` is 1.87%). ``priceImpactPct``
    is a ratio when it is at most 1 (``0.0187`` is 1.87%) and percentage points
    when it is larger. Null, blank and unreadable values are absent.
    """
    points = _optional_number(body, _IMPACT_POINTS)
    if points is not None:
        return Decimal(0) if points < 0 else points / Decimal(100)
    raw = _optional_number(body, _IMPACT_PCT)
    if raw is None:
        return None
    if raw < 0:
        return Decimal(0)
    if raw <= 1:
        return raw
    return raw / Decimal(100)


def parse_jupiter_order(
    body: Mapping[str, Any],
) -> tuple[int, int, Decimal | None, int, str, tuple[str, ...]]:
    """In, out, impact ratio or None, threshold, id and route labels.

    A missing or zero size is a refusal. A missing impact is ``None`` so the
    caller can compute it from the mid. It is not a refusal by itself.
    """
    quote = _unwrap_quote(body)
    try:
        in_amount = _whole_amount(_first_present(quote, _IN_KEYS))
        out_amount = _whole_amount(_first_present(quote, _OUT_KEYS))
        raw_threshold = quote.get("otherAmountThreshold", quote.get("other_amount_threshold"))
        threshold = out_amount if raw_threshold in (None, "") else _whole_amount(raw_threshold)
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise MarketQuoteError("quote_missing", "jupiter quote is missing size") from exc
    if in_amount <= 0 or out_amount <= 0 or threshold <= 0:
        raise MarketQuoteError("quote_missing", "jupiter quote is missing size")
    request_id = str(quote.get("requestId") or body.get("requestId") or "jupiter")
    if any(char.isspace() for char in request_id):
        request_id = "jupiter"
    return (
        in_amount,
        out_amount,
        _impact_ratio(quote),
        threshold,
        request_id[:64],
        _route_labels(quote),
    )


def quote_side(input_mint: str, output_mint: str) -> str:
    """``sell`` when the mint is spent for SOL. Every other pair is a buy."""
    if output_mint == WSOL_MINT and input_mint != WSOL_MINT:
        return "sell"
    return "buy"


def impact_versus_mid(
    *,
    side: str,
    in_amount: int,
    out_amount: int,
    mid_lamports_per_base: Decimal,
) -> Decimal:
    """Adverse impact of this in/out against the mid, as a ratio.

    A buy spends lamports, so the quote price is ``in/out``. A sell receives
    lamports, so the quote price is ``out/in``. Better than the mid is zero.
    """
    if in_amount <= 0 or out_amount <= 0 or mid_lamports_per_base <= 0:
        raise MarketQuoteError("quote_missing", "price impact is missing")
    if side == "sell":
        quote_price = Decimal(out_amount) / Decimal(in_amount)
        impact = (mid_lamports_per_base - quote_price) / mid_lamports_per_base
    else:
        quote_price = Decimal(in_amount) / Decimal(out_amount)
        impact = (quote_price - mid_lamports_per_base) / mid_lamports_per_base
    if not impact.is_finite():
        raise MarketQuoteError("quote_missing", "price impact is missing")
    if impact < 0:
        return Decimal(0)
    return impact


def resolve_price_impact(
    parsed: Decimal | None,
    *,
    side: str,
    in_amount: int,
    out_amount: int,
    mid_lamports_per_base: Decimal,
) -> Decimal:
    """Quoted impact, else the mid. A sell is never refused for a missing impact."""
    if parsed is not None and parsed.is_finite() and parsed >= 0:
        return parsed
    try:
        return impact_versus_mid(
            side=side,
            in_amount=in_amount,
            out_amount=out_amount,
            mid_lamports_per_base=mid_lamports_per_base,
        )
    except MarketQuoteError:
        if side == "sell":
            return Decimal(0)
        raise


def parse_sol_usd_usdc(out_amount: int) -> Decimal:
    """USD per SOL from a 1 SOL to USDC quote. USDC has 6 decimals."""
    if out_amount <= 0:
        raise MarketQuoteError("quote_missing", "SOL/USD quote missing")
    rate = Decimal(out_amount) / (Decimal(10) ** USDC_DECIMALS)
    if not rate.is_finite() or rate <= 0:
        raise MarketQuoteError("quote_missing", "SOL/USD quote missing")
    return rate


def parse_coingecko_sol_usd(body: Mapping[str, Any]) -> Decimal:
    try:
        raw = body["solana"]["usd"]
        rate = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise MarketQuoteError("quote_missing", "SOL/USD quote missing") from exc
    if not rate.is_finite() or rate <= 0:
        raise MarketQuoteError("quote_missing", "SOL/USD quote missing")
    return rate


def _decimal(value: object, *, code: str = "quote_missing") -> Decimal:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise MarketQuoteError(code, "market number is missing") from exc
    if not number.is_finite():
        raise MarketQuoteError(code, "market number is missing")
    return number


def _epoch(raw: object) -> float | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, (int, Decimal)):
        return float(raw)
    text = str(raw).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise MarketQuoteError("quote_missing", "market timestamp is unreadable") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def parse_geckoterminal(body: Mapping[str, Any]) -> MarketSnap:
    """Token price, liquidity and decimals. A stale ``updated_at`` refuses."""
    data = body.get("data")
    attrs = data.get("attributes") if isinstance(data, Mapping) else None
    if not isinstance(attrs, Mapping):
        raise MarketQuoteError("quote_missing", "geckoterminal price is missing")
    try:
        decimals = int(str(attrs["decimals"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise MarketQuoteError("quote_missing", "geckoterminal decimals are missing") from exc
    if not 0 <= decimals <= 18:
        raise MarketQuoteError("quote_missing", "geckoterminal decimals are missing")
    price_usd = _decimal(attrs.get("price_usd"))
    liquidity = _decimal(attrs.get("total_reserve_in_usd"))
    if price_usd <= 0 or liquidity <= 0:
        raise MarketQuoteError("quote_missing", "geckoterminal price or liquidity is missing")
    return MarketSnap(
        source="geckoterminal",
        price_native=None,
        price_usd=price_usd,
        liquidity_usd=liquidity,
        decimals=decimals,
        updated_at=_epoch(attrs.get("updated_at")),
    )


def parse_dexscreener(body: Mapping[str, Any], mint: str) -> MarketSnap:
    """The deepest Solana pair for ``mint``. No pair, price or liquidity refuses."""
    pairs = body.get("pairs")
    if not isinstance(pairs, list):
        raise MarketQuoteError("quote_missing", "dexscreener price is missing")
    best: tuple[Decimal, MarketSnap] | None = None
    for pair in pairs:
        if not isinstance(pair, Mapping) or str(pair.get("chainId") or "") != "solana":
            continue
        snap = _dex_pair(pair, mint)
        if snap is None:
            continue
        if best is None or snap.liquidity_usd > best[0]:
            best = (snap.liquidity_usd, snap)
    if best is None:
        raise MarketQuoteError("quote_missing", "dexscreener price or liquidity is missing")
    return best[1]


def _dex_pair(pair: Mapping[str, Any], mint: str) -> MarketSnap | None:
    base = pair.get("baseToken")
    quote = pair.get("quoteToken")
    liquidity = pair.get("liquidity")
    usable = (
        isinstance(base, Mapping) and isinstance(quote, Mapping) and isinstance(liquidity, Mapping)
    )
    if not usable:
        return None
    assert isinstance(base, Mapping)
    assert isinstance(quote, Mapping)
    assert isinstance(liquidity, Mapping)
    base_addr = str(base.get("address") or "")
    quote_addr = str(quote.get("address") or "")
    numbers = _dex_numbers(pair, liquidity)
    if numbers is None or mint not in (base_addr, quote_addr):
        return None
    liquidity_usd, price_native_raw, price_usd = numbers
    quote_is_sol = quote_addr == WSOL_MINT
    if base_addr == mint and quote_is_sol:
        price_native: Decimal | None = price_native_raw
    elif quote_addr == mint and base_addr == WSOL_MINT:
        price_native = Decimal(1) / price_native_raw
    else:
        price_native = None
    return MarketSnap(
        source="dexscreener",
        price_native=price_native,
        price_usd=price_usd,
        liquidity_usd=liquidity_usd,
        decimals=_optional_decimals(pair.get("decimals")),
        updated_at=_epoch(pair.get("updated_at")),
    )


def _dex_numbers(
    pair: Mapping[str, Any], liquidity: Mapping[str, Any]
) -> tuple[Decimal, Decimal, Decimal] | None:
    try:
        liquidity_usd = _decimal(liquidity.get("usd"))
        price_native_raw = _decimal(pair.get("priceNative"))
        price_usd = _decimal(pair.get("priceUsd"))
    except MarketQuoteError:
        return None
    if liquidity_usd <= 0 or price_usd <= 0 or price_native_raw <= 0:
        return None
    return liquidity_usd, price_native_raw, price_usd


def _optional_decimals(raw: object) -> int | None:
    if raw in (None, ""):
        return None
    try:
        return int(str(raw))
    except ValueError:
        return None


def _stale(snap: MarketSnap, now: float, max_age_s: float) -> bool:
    if snap.updated_at is None:
        return False
    age = now - snap.updated_at
    return age < 0 or age > max_age_s


def select_market(
    snaps: list[MarketSnap],
    *,
    sol_usd: Decimal,
    now: float,
    max_age_s: float,
) -> tuple[str, Decimal, Decimal, int]:
    """Price in lamports per base unit, liquidity and decimals. Stale snaps are dropped.

    DexScreener can supply the SOL price and liquidity while GeckoTerminal supplies
    decimals. A stale source is not mined for the missing field.
    """
    fresh = [snap for snap in snaps if not _stale(snap, now, max_age_s)]
    if snaps and not fresh:
        raise MarketQuoteError("quote_stale", "market price is stale")
    decimals = next((snap.decimals for snap in fresh if snap.decimals is not None), None)
    priced = [
        snap
        for snap in fresh
        if snap.liquidity_usd > 0 and (snap.price_native is not None or snap.price_usd is not None)
    ]
    if decimals is None or not priced or sol_usd <= 0:
        raise MarketQuoteError("quote_missing", "market price, liquidity or decimals are missing")
    priced.sort(key=lambda snap: snap.liquidity_usd, reverse=True)
    chosen = priced[0]
    whole = Decimal(10) ** decimals
    if chosen.price_native is not None and chosen.price_native > 0:
        lamports = chosen.price_native * LAMPORTS_PER_SOL / whole
    elif chosen.price_usd is not None and chosen.price_usd > 0:
        lamports = chosen.price_usd / sol_usd * LAMPORTS_PER_SOL / whole
    else:
        raise MarketQuoteError("quote_missing", "market price is missing")
    if not lamports.is_finite() or lamports <= 0:
        raise MarketQuoteError("quote_missing", "market price is missing")
    return chosen.source, lamports, chosen.liquidity_usd, decimals


def enforce_buy(
    mark: MarketMark,
    *,
    lamports: int,
    slippage_bps: int,
    now: float,
    liquidity_multiple: int,
) -> None:
    """Refuse a buy quote that is stale, incomplete, or past the configured slippage."""
    mark.require_fresh(now)
    if mark.in_amount != lamports or mark.out_amount <= 0:
        raise MarketQuoteError("quote_missing", "buy quote did not price the requested size")
    if mark.out_amount < mark.other_amount_threshold:
        raise MarketQuoteError("slippage", "quote out is below the quote minimum")
    _impact_within(mark, slippage_bps)
    if mark.price_lamports_per_base <= 0 or mark.sol_usd <= 0 or mark.liquidity_usd <= 0:
        raise MarketQuoteError("quote_missing", "market price or liquidity is missing")
    quote_price = Decimal(mark.in_amount) / Decimal(mark.out_amount)
    cap = mark.price_lamports_per_base * Decimal(10_000 + slippage_bps) / Decimal(10_000)
    if quote_price > cap:
        raise MarketQuoteError("slippage", "quote price exceeds max slippage versus the market")
    trade_usd = (Decimal(lamports) / LAMPORTS_PER_SOL) * mark.sol_usd
    if mark.liquidity_usd < trade_usd * Decimal(liquidity_multiple):
        raise MarketQuoteError("below_liquidity_floor", "liquidity is below the configured floor")


def enforce_sell(
    mark: MarketMark,
    *,
    token_units: int,
    slippage_bps: int,
    now: float,
) -> None:
    """Refuse a sell quote that is stale or pays less than the market minus slippage."""
    mark.require_fresh(now)
    if mark.in_amount != token_units or mark.out_amount <= 0:
        raise MarketQuoteError("quote_missing", "sell quote did not price the requested size")
    if mark.out_amount < mark.other_amount_threshold:
        raise MarketQuoteError("slippage", "quote out is below the quote minimum")
    _impact_within(mark, slippage_bps)
    if mark.price_lamports_per_base <= 0:
        raise MarketQuoteError("quote_missing", "market price is missing")
    quote_price = Decimal(mark.out_amount) / Decimal(token_units)
    floor = mark.price_lamports_per_base * Decimal(10_000 - slippage_bps) / Decimal(10_000)
    if quote_price < floor:
        raise MarketQuoteError("slippage", "quote price exceeds max slippage versus the market")


def enforce_mark(mark: MarketMark, *, now: float) -> None:
    """A monitor mark needs a fresh price. Zero is a real print; a gap is not."""
    mark.require_fresh(now)
    if mark.price_lamports_per_base < 0 or mark.liquidity_usd <= 0:
        raise MarketQuoteError("quote_missing", "market price or liquidity is missing")


def _impact_within(mark: MarketMark, slippage_bps: int) -> None:
    if not mark.price_impact_ratio.is_finite() or mark.price_impact_ratio < 0:
        raise MarketQuoteError("quote_missing", "price impact is missing")
    impact_bps = int(
        (mark.price_impact_ratio * Decimal(10_000)).to_integral_value(rounding="ROUND_HALF_UP")
    )
    if impact_bps > slippage_bps:
        raise MarketQuoteError("slippage", "price impact exceeds max slippage")


def _loads(text: str) -> Any:
    try:
        return json.loads(text, parse_float=Decimal)
    except ValueError as exc:
        raise MarketQuoteError("quote_missing", "quote body is not json") from exc


class HttpQuoteBook:
    """Jupiter plus DexScreener or GeckoTerminal, and the RPC list when asked."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        clock: Clock,
        *,
        quote_url: str,
        max_age_s: float,
        use_rpc: bool = False,
        rpc_endpoints: tuple[str, ...] = (),
        rpc_api_key: SecretStr | None = None,
        api_key_hosts: tuple[str, ...] = (),
        rpc: MintReader | None = None,
        rng_seed: int = 20260101,
    ) -> None:
        self._client = client
        self._clock = clock
        self._quote_url = require_quote_url(quote_url)
        self._max_age_s = max_age_s
        self._use_rpc = use_rpc
        self._rpc = rpc
        self._rpc_endpoints = rpc_endpoints
        self._rpc_api_key = rpc_api_key if rpc_api_key is not None else SecretStr("")
        self._api_key_hosts = api_key_hosts
        self._rng_seed = rng_seed

    async def sol_usd(self, now: float) -> Decimal:
        del now
        try:
            body = await self._get_json(
                self._quote_url,
                {
                    "inputMint": WSOL_MINT,
                    "outputMint": USDC_MINT,
                    "amount": str(int(LAMPORTS_PER_SOL)),
                    "slippageBps": "50",
                },
                "jupiter",
            )
            _in_amount, out_amount, *_rest = parse_jupiter_order(body)
            return parse_sol_usd_usdc(out_amount)
        except MarketQuoteError:
            logger.warning("live quote sol usd source=jupiter error=MarketQuoteError")
        body = await self._get_json(
            COINGECKO_PRICE_URL,
            {"ids": "solana", "vs_currencies": "usd"},
            "coingecko",
        )
        if not isinstance(body, Mapping):
            raise MarketQuoteError("quote_missing", "SOL/USD quote missing")
        return parse_coingecko_sol_usd(body)

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> MarketMark:
        await self._confirm_mint(mint)
        quoted, market, rate, side = await self._bundle(
            mint,
            input_mint=WSOL_MINT,
            output_mint=mint,
            amount=lamports,
            slippage_bps=slippage_bps,
            now=now,
        )
        return self._mark(mint, quoted, market, rate, now, side=side)

    async def sell(self, mint: str, token_units: int, slippage_bps: int, now: float) -> MarketMark:
        await self._confirm_mint(mint)
        quoted, market, rate, side = await self._bundle(
            mint,
            input_mint=mint,
            output_mint=WSOL_MINT,
            amount=token_units,
            slippage_bps=slippage_bps,
            now=now,
        )
        return self._mark(mint, quoted, market, rate, now, side=side)

    async def mark(self, mint: str, now: float) -> MarketMark:
        await self._confirm_mint(mint)
        rate = await self.sol_usd(now)
        market = await self._market(mint, sol_usd=rate, now=now)
        source, price, liquidity, decimals = market
        return MarketMark(
            mint=mint,
            source=source,
            fetched_at=now,
            max_age_s=self._max_age_s,
            sol_usd=rate,
            price_lamports_per_base=price,
            liquidity_usd=liquidity,
            decimals=decimals,
            in_amount=0,
            out_amount=0,
            price_impact_ratio=Decimal(0),
            other_amount_threshold=0,
            quote_id="mark",
        )

    async def _bundle(
        self,
        mint: str,
        *,
        input_mint: str,
        output_mint: str,
        amount: int,
        slippage_bps: int,
        now: float,
    ) -> tuple[
        tuple[int, int, Decimal | None, int, str, tuple[str, ...]],
        tuple[str, Decimal, Decimal, int],
        Decimal,
        str,
    ]:
        rate = await self.sol_usd(now)
        body = await self._get_json(
            self._quote_url,
            {
                "inputMint": input_mint,
                "outputMint": output_mint,
                "amount": str(amount),
                "slippageBps": str(slippage_bps),
            },
            "jupiter",
        )
        if not isinstance(body, Mapping):
            raise MarketQuoteError("quote_missing", "jupiter quote is missing size")
        quoted = parse_jupiter_order(body)
        market = await self._market(mint, sol_usd=rate, now=now)
        return quoted, market, rate, quote_side(input_mint, output_mint)

    async def _market(
        self, mint: str, *, sol_usd: Decimal, now: float
    ) -> tuple[str, Decimal, Decimal, int]:
        snaps: list[MarketSnap] = []
        stale = False
        for source, snap in (
            ("geckoterminal", self._gecko(mint)),
            ("dexscreener", self._dex(mint)),
        ):
            try:
                snaps.append(await snap)
            except MarketQuoteError as exc:
                logger.warning("live quote market source=%s error=%s", source, exc.code)
                stale = stale or exc.code == "quote_stale"
        if not snaps and stale:
            raise MarketQuoteError("quote_stale", "market price is stale")
        return select_market(snaps, sol_usd=sol_usd, now=now, max_age_s=self._max_age_s)

    async def _gecko(self, mint: str) -> MarketSnap:
        body = await self._get_json(GECKO_URL + mint, None, "geckoterminal")
        if not isinstance(body, Mapping):
            raise MarketQuoteError("quote_missing", "geckoterminal price is missing")
        return parse_geckoterminal(body)

    async def _dex(self, mint: str) -> MarketSnap:
        body = await self._get_json(DEXSCREENER_URL + mint, None, "dexscreener")
        if not isinstance(body, Mapping):
            raise MarketQuoteError("quote_missing", "dexscreener price is missing")
        return parse_dexscreener(body, mint)

    def _mark(
        self,
        mint: str,
        quoted: tuple[int, int, Decimal | None, int, str, tuple[str, ...]],
        market: tuple[str, Decimal, Decimal, int],
        rate: Decimal,
        now: float,
        *,
        side: str,
    ) -> MarketMark:
        in_amount, out_amount, parsed_impact, threshold, quote_id, route = quoted
        source, price, liquidity, decimals = market
        impact = resolve_price_impact(
            parsed_impact,
            side=side,
            in_amount=in_amount,
            out_amount=out_amount,
            mid_lamports_per_base=price,
        )
        return MarketMark(
            mint=mint,
            source=f"jupiter+{source}",
            fetched_at=now,
            max_age_s=self._max_age_s,
            sol_usd=rate,
            price_lamports_per_base=price,
            liquidity_usd=liquidity,
            decimals=decimals,
            in_amount=in_amount,
            out_amount=out_amount,
            price_impact_ratio=impact,
            other_amount_threshold=threshold,
            quote_id=quote_id,
            route=route,
        )

    async def _confirm_mint(self, mint: str) -> None:
        if not self._use_rpc:
            return
        reader = self._rpc if self._rpc is not None else self._rpc_client()
        try:
            result = await reader.call("getAccountInfo", [mint, {"encoding": "base64"}])
        except (RpcError, DataStale) as exc:
            logger.warning("live quote rpc failed error=%s", type(exc).__name__)
            raise MarketQuoteError("quote_missing", "rpc mint read failed") from exc
        if not isinstance(result, Mapping) or result.get("value") is None:
            raise MarketQuoteError("quote_missing", "rpc mint account missing")

    def _rpc_client(self) -> RpcClient:
        if not self._rpc_endpoints:
            raise MarketQuoteError("quote_missing", "rpc configured with no endpoints")
        return RpcClient(
            self._rpc_endpoints,
            self._client,
            self._clock,
            make_rng(self._rng_seed),
            api_key=self._rpc_api_key,
            api_key_hosts=self._api_key_hosts,
            retry=_RPC_RETRY,
        )

    async def _get_json(self, url: str, params: dict[str, str] | None, source: str) -> Any:
        try:
            response = await self._client.get(url, params=params, timeout=12.0)
            response.raise_for_status()
            return _loads(response.text)
        except MarketQuoteError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("live quote failed source=%s error=%s", source, type(exc).__name__)
            raise MarketQuoteError("quote_missing", f"{source} quote failed") from exc
