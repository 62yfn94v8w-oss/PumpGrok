"""Jupiter order and quote shapes for paper buys and sells. No network."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from pumpgrok.execution.market_quotes import (
    MarketMark,
    MarketQuoteError,
    enforce_sell,
    impact_versus_mid,
    parse_jupiter_order,
    quote_side,
    resolve_price_impact,
)
from pumpgrok.execution.paper_roundtrip import WSOL_MINT

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "quotes"
MINT = "8qaUqpEvLPLL7Yy8Qrh9U3Bm2XfQgaHRRSc3iDe7pump"
NOW = 1_769_900_000.0
IMPACT = Decimal("0.0187")


def _load(name: str) -> dict[str, object]:
    body = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(body, dict)
    return body


def test_each_shape_parses_amounts_and_impact() -> None:
    points = parse_jupiter_order(_load("jupiter_v2_order_price_impact.json"))
    ratio = parse_jupiter_order(_load("jupiter_quote_price_impact_pct.json"))
    pct_points = parse_jupiter_order(_load("jupiter_quote_impact_pct_points.json"))
    nested = parse_jupiter_order(_load("jupiter_order_nested_quote.json"))
    sized = parse_jupiter_order(_load("jupiter_size_alias.json"))
    for parsed in (points, ratio, pct_points, nested, sized):
        assert parsed[0] == 1_000_000
        assert parsed[1] == 500_000_000
        assert parsed[2] == IMPACT
    assert points[5] == ("Pump.fun Amm",)
    assert ratio[5] == ("Meteora DLMM",)
    assert nested[4] == "outer-order-id"
    assert nested[5] == ("Pump.fun Amm", "Meteora DLMM", "Meteora DLMM")


def test_buy_and_sell_pumpswap_meteora_routes() -> None:
    buy = _load("jupiter_buy_pumpswap_meteora.json")
    sell = _load("jupiter_sell_pumpswap_meteora.json")
    assert quote_side(str(buy["inputMint"]), str(buy["outputMint"])) == "buy"
    assert quote_side(str(sell["inputMint"]), str(sell["outputMint"])) == "sell"
    assert str(sell["outputMint"]) == WSOL_MINT
    parsed_buy = parse_jupiter_order(buy)
    parsed_sell = parse_jupiter_order(sell)
    assert parsed_buy[2] == IMPACT
    assert parsed_buy[5] == ("Pump.fun Amm", "Meteora DLMM", "Meteora DLMM")
    assert parsed_sell[2] is None
    assert parsed_sell[5] == ("Meteora DLMM", "Meteora DLMM", "Pump.fun Amm")
    assert parsed_sell[0] == 982_164
    assert parsed_sell[1] == 981_300


def test_missing_out_amount_is_refused_and_a_stale_sell_is_refused() -> None:
    with pytest.raises(MarketQuoteError, match="missing size"):
        parse_jupiter_order(_load("jupiter_missing_out_amount.json"))
    mark = MarketMark(
        mint=MINT,
        source="jupiter+dexscreener",
        fetched_at=NOW - 120,
        max_age_s=60,
        sol_usd=Decimal("100"),
        price_lamports_per_base=Decimal(1000),
        liquidity_usd=Decimal(1_000_000),
        decimals=6,
        in_amount=10,
        out_amount=10_000,
        price_impact_ratio=Decimal(0),
        other_amount_threshold=10_000,
        quote_id="stale-sell",
    )
    with pytest.raises(MarketQuoteError, match="freshness"):
        enforce_sell(mark, token_units=10, slippage_bps=300, now=NOW)


def test_missing_impact_is_computed_and_never_blocks_a_sell() -> None:
    """1.87% under a 1000 lamports/base mid stays inside a 300 bps exit."""
    sell = parse_jupiter_order(_load("jupiter_sell_pumpswap_meteora.json"))
    assert sell[2] is None
    units = 1000
    received = 981_300
    mid = Decimal(1000)
    computed = impact_versus_mid(
        side="sell", in_amount=units, out_amount=received, mid_lamports_per_base=mid
    )
    resolved = resolve_price_impact(
        None, side="sell", in_amount=units, out_amount=received, mid_lamports_per_base=mid
    )
    assert resolved == computed == Decimal(187) / Decimal(10000)
    assert (
        resolve_price_impact(
            None,
            side="sell",
            in_amount=units,
            out_amount=received,
            mid_lamports_per_base=Decimal(0),
        )
        == 0
    )
    with pytest.raises(MarketQuoteError, match="price impact"):
        resolve_price_impact(
            None,
            side="buy",
            in_amount=1_000_000,
            out_amount=500_000_000,
            mid_lamports_per_base=Decimal(0),
        )
    fresh = MarketMark(
        mint=MINT,
        source="jupiter+dexscreener",
        fetched_at=NOW,
        max_age_s=60,
        sol_usd=Decimal("100"),
        price_lamports_per_base=mid,
        liquidity_usd=Decimal(1_000_000),
        decimals=6,
        in_amount=units,
        out_amount=received,
        price_impact_ratio=resolved,
        other_amount_threshold=received,
        quote_id="sell-no-impact-field",
        route=sell[5],
    )
    enforce_sell(fresh, token_units=units, slippage_bps=300, now=NOW)
