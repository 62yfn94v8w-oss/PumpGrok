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


class LiveQuoteError(RuntimeError):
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
class LiveMark:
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
            raise LiveQuoteError("quote_stale", "quote is outside the freshness window")


class LiveQuoteBook(Protocol):
    """The paper path's quote source. Tests supply a scripted book."""

    async def sol_usd(self, now: float) -> Decimal: ...

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> LiveMark: ...

    async def sell(
        self, mint: str, token_units: int, slippage_bps: int, now: float
    ) -> LiveMark: ...

    async def mark(self, mint: str, now: float) -> LiveMark: ...


class MintReader(Protocol):
    async def call(self, method: str, params: list[Any]) -> Any: ...


def require_quote_url(url: str) -> str:
    """Refuse an execute, build or submit URL. The quote URL itself is not logged."""
    path = urlsplit(url).path.rstrip("/").lower()
    if any(path.endswith(tail) for tail in _FORBIDDEN_QUOTE_TAILS):
        raise LiveQuoteError("quote_refused", "quote url is not a quote endpoint")
    return url


def parse_jupiter_order(
    body: Mapping[str, Any],
) -> tuple[int, int, Decimal, int, str, tuple[str, ...]]:
    """Out amount, impact ratio and threshold. Missing impact or size is a refusal."""
    try:
        in_amount = int(str(body["inAmount"]))
        out_amount = int(str(body["outAmount"]))
        raw_threshold = body.get("otherAmountThreshold")
        threshold = out_amount if raw_threshold in (None, "") else int(str(raw_threshold))
        impact_pct = Decimal(str(body["priceImpact"]))
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise LiveQuoteError(
            "quote_missing", "jupiter quote is missing price impact or size"
        ) from exc
    if (
        in_amount <= 0
        or out_amount <= 0
        or threshold <= 0
        or not impact_pct.is_finite()
        or impact_pct < 0
    ):
        raise LiveQuoteError("quote_missing", "jupiter quote is missing price impact or size")
    request_id = str(body.get("requestId") or "jupiter")
    if any(char.isspace() for char in request_id):
        request_id = "jupiter"
    labels: list[str] = []
    plan = body.get("routePlan") or []
    if isinstance(plan, list):
        for hop in plan:
            if not isinstance(hop, Mapping):
                continue
            info = hop.get("swapInfo")
            label = ""
            if isinstance(info, Mapping):
                label = str(info.get("label") or "")
            if label:
                labels.append(label[:32])
    return (
        in_amount,
        out_amount,
        impact_pct / Decimal(100),
        threshold,
        request_id[:64],
        tuple(labels),
    )


def parse_sol_usd_usdc(out_amount: int) -> Decimal:
    """USD per SOL from a 1 SOL to USDC quote. USDC has 6 decimals."""
    if out_amount <= 0:
        raise LiveQuoteError("quote_missing", "SOL/USD quote missing")
    rate = Decimal(out_amount) / (Decimal(10) ** USDC_DECIMALS)
    if not rate.is_finite() or rate <= 0:
        raise LiveQuoteError("quote_missing", "SOL/USD quote missing")
    return rate


def parse_coingecko_sol_usd(body: Mapping[str, Any]) -> Decimal:
    try:
        raw = body["solana"]["usd"]
        rate = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise LiveQuoteError("quote_missing", "SOL/USD quote missing") from exc
    if not rate.is_finite() or rate <= 0:
        raise LiveQuoteError("quote_missing", "SOL/USD quote missing")
    return rate


def _decimal(value: object, *, code: str = "quote_missing") -> Decimal:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveQuoteError(code, "market number is missing") from exc
    if not number.is_finite():
        raise LiveQuoteError(code, "market number is missing")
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
        raise LiveQuoteError("quote_missing", "market timestamp is unreadable") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def parse_geckoterminal(body: Mapping[str, Any]) -> MarketSnap:
    """Token price, liquidity and decimals. A stale ``updated_at`` refuses."""
    data = body.get("data")
    attrs = data.get("attributes") if isinstance(data, Mapping) else None
    if not isinstance(attrs, Mapping):
        raise LiveQuoteError("quote_missing", "geckoterminal price is missing")
    try:
        decimals = int(str(attrs["decimals"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise LiveQuoteError("quote_missing", "geckoterminal decimals are missing") from exc
    if not 0 <= decimals <= 18:
        raise LiveQuoteError("quote_missing", "geckoterminal decimals are missing")
    price_usd = _decimal(attrs.get("price_usd"))
    liquidity = _decimal(attrs.get("total_reserve_in_usd"))
    if price_usd <= 0 or liquidity <= 0:
        raise LiveQuoteError("quote_missing", "geckoterminal price or liquidity is missing")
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
        raise LiveQuoteError("quote_missing", "dexscreener price is missing")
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
        raise LiveQuoteError("quote_missing", "dexscreener price or liquidity is missing")
    return best[1]


def _dex_pair(pair: Mapping[str, Any], mint: str) -> MarketSnap | None:
    base = pair.get("baseToken")
    quote = pair.get("quoteToken")
    liquidity = pair.get("liquidity")
    usable = (
        isinstance(base, Mapping)
        and isinstance(quote, Mapping)
        and isinstance(liquidity, Mapping)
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
    except LiveQuoteError:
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
        raise LiveQuoteError("quote_stale", "market price is stale")
    decimals = next((snap.decimals for snap in fresh if snap.decimals is not None), None)
    priced = [
        snap
        for snap in fresh
        if snap.liquidity_usd > 0 and (snap.price_native is not None or snap.price_usd is not None)
    ]
    if decimals is None or not priced or sol_usd <= 0:
        raise LiveQuoteError("quote_missing", "market price, liquidity or decimals are missing")
    priced.sort(key=lambda snap: snap.liquidity_usd, reverse=True)
    chosen = priced[0]
    whole = Decimal(10) ** decimals
    if chosen.price_native is not None and chosen.price_native > 0:
        lamports = chosen.price_native * LAMPORTS_PER_SOL / whole
    elif chosen.price_usd is not None and chosen.price_usd > 0:
        lamports = chosen.price_usd / sol_usd * LAMPORTS_PER_SOL / whole
    else:
        raise LiveQuoteError("quote_missing", "market price is missing")
    if not lamports.is_finite() or lamports <= 0:
        raise LiveQuoteError("quote_missing", "market price is missing")
    return chosen.source, lamports, chosen.liquidity_usd, decimals


def enforce_buy(
    mark: LiveMark,
    *,
    lamports: int,
    slippage_bps: int,
    now: float,
    liquidity_multiple: int,
) -> None:
    """Refuse a buy quote that is stale, incomplete, or past the configured slippage."""
    mark.require_fresh(now)
    if mark.in_amount != lamports or mark.out_amount <= 0:
        raise LiveQuoteError("quote_missing", "buy quote did not price the requested size")
    if mark.out_amount < mark.other_amount_threshold:
        raise LiveQuoteError("slippage", "quote out is below the quote minimum")
    _impact_within(mark, slippage_bps)
    if mark.price_lamports_per_base <= 0 or mark.sol_usd <= 0 or mark.liquidity_usd <= 0:
        raise LiveQuoteError("quote_missing", "market price or liquidity is missing")
    quote_price = Decimal(mark.in_amount) / Decimal(mark.out_amount)
    cap = mark.price_lamports_per_base * Decimal(10_000 + slippage_bps) / Decimal(10_000)
    if quote_price > cap:
        raise LiveQuoteError("slippage", "quote price exceeds max slippage versus the market")
    trade_usd = (Decimal(lamports) / LAMPORTS_PER_SOL) * mark.sol_usd
    if mark.liquidity_usd < trade_usd * Decimal(liquidity_multiple):
        raise LiveQuoteError("below_liquidity_floor", "liquidity is below the configured floor")


def enforce_sell(
    mark: LiveMark,
    *,
    token_units: int,
    slippage_bps: int,
    now: float,
) -> None:
    """Refuse a sell quote that is stale or pays less than the market minus slippage."""
    mark.require_fresh(now)
    if mark.in_amount != token_units or mark.out_amount <= 0:
        raise LiveQuoteError("quote_missing", "sell quote did not price the requested size")
    if mark.out_amount < mark.other_amount_threshold:
        raise LiveQuoteError("slippage", "quote out is below the quote minimum")
    _impact_within(mark, slippage_bps)
    if mark.price_lamports_per_base <= 0:
        raise LiveQuoteError("quote_missing", "market price is missing")
    quote_price = Decimal(mark.out_amount) / Decimal(token_units)
    floor = mark.price_lamports_per_base * Decimal(10_000 - slippage_bps) / Decimal(10_000)
    if quote_price < floor:
        raise LiveQuoteError("slippage", "quote price exceeds max slippage versus the market")


def enforce_mark(mark: LiveMark, *, now: float) -> None:
    """A monitor mark needs a fresh price. Zero is a real print; a gap is not."""
    mark.require_fresh(now)
    if mark.price_lamports_per_base < 0 or mark.liquidity_usd <= 0:
        raise LiveQuoteError("quote_missing", "market price or liquidity is missing")


def _impact_within(mark: LiveMark, slippage_bps: int) -> None:
    if not mark.price_impact_ratio.is_finite() or mark.price_impact_ratio < 0:
        raise LiveQuoteError("quote_missing", "price impact is missing")
    impact_bps = int(
        (mark.price_impact_ratio * Decimal(10_000)).to_integral_value(rounding="ROUND_HALF_UP")
    )
    if impact_bps > slippage_bps:
        raise LiveQuoteError("slippage", "price impact exceeds max slippage")


def _loads(text: str) -> Any:
    try:
        return json.loads(text, parse_float=Decimal)
    except ValueError as exc:
        raise LiveQuoteError("quote_missing", "quote body is not json") from exc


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
        except LiveQuoteError:
            logger.warning("live quote sol usd source=jupiter error=LiveQuoteError")
        body = await self._get_json(
            COINGECKO_PRICE_URL,
            {"ids": "solana", "vs_currencies": "usd"},
            "coingecko",
        )
        if not isinstance(body, Mapping):
            raise LiveQuoteError("quote_missing", "SOL/USD quote missing")
        return parse_coingecko_sol_usd(body)

    async def buy(self, mint: str, lamports: int, slippage_bps: int, now: float) -> LiveMark:
        await self._confirm_mint(mint)
        quoted, market, rate = await self._bundle(
            mint,
            input_mint=WSOL_MINT,
            output_mint=mint,
            amount=lamports,
            slippage_bps=slippage_bps,
            now=now,
        )
        return self._mark(mint, quoted, market, rate, now)

    async def sell(self, mint: str, token_units: int, slippage_bps: int, now: float) -> LiveMark:
        await self._confirm_mint(mint)
        quoted, market, rate = await self._bundle(
            mint,
            input_mint=mint,
            output_mint=WSOL_MINT,
            amount=token_units,
            slippage_bps=slippage_bps,
            now=now,
        )
        return self._mark(mint, quoted, market, rate, now)

    async def mark(self, mint: str, now: float) -> LiveMark:
        await self._confirm_mint(mint)
        rate = await self.sol_usd(now)
        market = await self._market(mint, sol_usd=rate, now=now)
        source, price, liquidity, decimals = market
        return LiveMark(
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
        tuple[int, int, Decimal, int, str, tuple[str, ...]],
        tuple[str, Decimal, Decimal, int],
        Decimal,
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
            raise LiveQuoteError("quote_missing", "jupiter quote is missing price impact or size")
        quoted = parse_jupiter_order(body)
        market = await self._market(mint, sol_usd=rate, now=now)
        return quoted, market, rate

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
            except LiveQuoteError as exc:
                logger.warning("live quote market source=%s error=%s", source, exc.code)
                stale = stale or exc.code == "quote_stale"
        if not snaps and stale:
            raise LiveQuoteError("quote_stale", "market price is stale")
        return select_market(snaps, sol_usd=sol_usd, now=now, max_age_s=self._max_age_s)

    async def _gecko(self, mint: str) -> MarketSnap:
        body = await self._get_json(GECKO_URL + mint, None, "geckoterminal")
        if not isinstance(body, Mapping):
            raise LiveQuoteError("quote_missing", "geckoterminal price is missing")
        return parse_geckoterminal(body)

    async def _dex(self, mint: str) -> MarketSnap:
        body = await self._get_json(DEXSCREENER_URL + mint, None, "dexscreener")
        if not isinstance(body, Mapping):
            raise LiveQuoteError("quote_missing", "dexscreener price is missing")
        return parse_dexscreener(body, mint)

    def _mark(
        self,
        mint: str,
        quoted: tuple[int, int, Decimal, int, str, tuple[str, ...]],
        market: tuple[str, Decimal, Decimal, int],
        rate: Decimal,
        now: float,
    ) -> LiveMark:
        in_amount, out_amount, impact, threshold, quote_id, route = quoted
        source, price, liquidity, decimals = market
        return LiveMark(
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
            raise LiveQuoteError("quote_missing", "rpc mint read failed") from exc
        if not isinstance(result, Mapping) or result.get("value") is None:
            raise LiveQuoteError("quote_missing", "rpc mint account missing")

    def _rpc_client(self) -> RpcClient:
        if not self._rpc_endpoints:
            raise LiveQuoteError("quote_missing", "rpc configured with no endpoints")
        return RpcClient(
            self._rpc_endpoints,
            self._client,
            self._clock,
            make_rng(self._rng_seed),
            api_key=self._rpc_api_key,
            api_key_hosts=self._api_key_hosts,
            retry=_RPC_RETRY,
        )

    async def _get_json(
        self, url: str, params: dict[str, str] | None, source: str
    ) -> Any:
        try:
            response = await self._client.get(url, params=params, timeout=12.0)
            response.raise_for_status()
            return _loads(response.text)
        except LiveQuoteError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("live quote failed source=%s error=%s", source, type(exc).__name__)
            raise LiveQuoteError("quote_missing", f"{source} quote failed") from exc
