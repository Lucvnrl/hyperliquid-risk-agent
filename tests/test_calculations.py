"""Core risk calculations: leverage, liquidation distance, unified collateral ratio and
standard maintenance %. Expected values are worked out in conftest.py."""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from hyperliquid_risk_agent import CollateralPool, MarginSummary, Position
from hyperliquid_risk_agent.cli import render
from hyperliquid_risk_agent.server import _verdict

from .conftest import SAMPLE_ADDRESS, STANDARD, UNIFIED

D = Decimal


def snapshot(client_for, account):
    return client_for(account).get_snapshot(SAMPLE_ADDRESS, funding_days=0)


def by_coin(snap):
    return {p.coin: p for p in snap.positions}


# --- liquidation distance --------------------------------------------------------------


def make_position(size, value, liq):
    return Position(
        coin="BTC", size=D(size), entry_price=D("1"), leverage=10, margin_type="cross",
        position_value=D(value), unrealized_pnl=D(0),
        liquidation_price=None if liq is None else D(liq), margin_used=D(0),
    )


@pytest.mark.parametrize(
    ("size", "value", "liq", "mark", "distance"),
    [
        ("0.5", "25000", "30000", "50000", "40"),  # long: price must fall 40%
        ("-2", "5000", "2750", "2500", "10"),  # short: price must rise 10%
        ("1", "100", "100", "100", "0"),  # at the liquidation price
    ],
)
def test_liquidation_distance(size, value, liq, mark, distance):
    p = make_position(size, value, liq)
    assert p.mark_price == D(mark)
    assert p.liq_distance_pct == D(distance)


def test_liquidation_distance_is_none_without_liquidation_price():
    assert make_position("1", "100", None).liq_distance_pct is None


def test_side():
    assert make_position("0.5", "1", None).side == "LONG"
    assert make_position("-0.5", "1", None).side == "SHORT"


# --- standard account ------------------------------------------------------------------


def test_standard_positions_across_all_dexes(client_for):
    snap = snapshot(client_for, STANDARD)
    positions = by_coin(snap)
    assert set(positions) == {"BTC", "ETH", "xyz:TSLA"}
    assert positions["BTC"].liq_distance_pct == 40
    assert positions["ETH"].liq_distance_pct == 10
    assert positions["xyz:TSLA"].liq_distance_pct is None


def test_standard_leverage_and_maintenance_per_dex(client_for):
    snap = snapshot(client_for, STANDARD)
    main, xyz, cash = snap.dexes
    assert [d.dex for d in snap.dexes] == ["", "xyz", "cash"]
    assert snap.margin is main.margin

    assert main.margin.account_leverage == 3
    # Cross maintenance over the cross account value, without the isolated margin.
    assert main.margin.maintenance_ratio_pct == 5
    assert xyz.margin.account_leverage == 2
    assert xyz.margin.maintenance_ratio_pct == 4
    assert cash.is_empty and not main.is_empty


def test_standard_account_has_no_collateral_pools(client_for):
    client = client_for(STANDARD)
    snap = client.get_snapshot(SAMPLE_ADDRESS, funding_days=0)
    assert snap.is_standard and not snap.is_unified
    assert snap.collateral == []
    # Standard mode never needs spot balances or DEX collateral tokens.
    assert "spotClearinghouseState" not in client.calls
    assert "meta" not in client.calls


def test_margin_summary_with_zero_account_value():
    m = MarginSummary(
        account_value=D(0), total_notional=D(0), total_margin_used=D(0),
        maintenance_margin=D(0), withdrawable=D(0), cross_account_value=D(0),
    )
    assert m.account_leverage == 0
    assert m.maintenance_ratio_pct == 0


# --- unified account -------------------------------------------------------------------


def test_unified_collateral_pools(client_for):
    snap = snapshot(client_for, UNIFIED)
    assert snap.is_unified

    usdc, usdt0 = snap.collateral
    assert usdc.token == "USDC"
    assert usdc.dexes == [""]  # xyz is also USDC-margined, but has no positions
    assert usdc.balance == 5500
    assert usdc.isolated_margin == 500
    assert usdc.available == 5000
    assert usdc.cross_maintenance == 250
    assert usdc.ratio_pct == 5
    assert usdc.cross_notional == 30000
    assert usdc.leverage == D(30000) / D(5500)

    assert usdt0.token == "USDT0"
    assert usdt0.dexes == ["cash"]
    assert usdt0.available == 1000
    assert usdt0.ratio_pct == 10
    assert usdt0.leverage == 2


def test_unified_positions_use_api_liquidation_prices(client_for):
    positions = by_coin(snapshot(client_for, UNIFIED))
    assert positions["BTC"].liq_distance_pct == 20
    assert positions["ETH"].liq_distance_pct == 20
    assert positions["cash:GOLD"].liq_distance_pct == 30


def test_unified_collateral_token_without_spot_balance(client_for):
    account = copy.deepcopy(UNIFIED)
    account["spot"]["balances"] = [b for b in account["spot"]["balances"] if b["coin"] != "USDT0"]
    client = client_for(account)
    snap = client.get_snapshot(SAMPLE_ADDRESS, funding_days=0)
    usdt0 = snap.collateral[1]
    assert usdt0.token == "USDT0"  # name looked up in spotMeta
    assert usdt0.balance == 0
    assert usdt0.ratio_pct is None  # nothing available to back the cross position
    assert usdt0.leverage == 0
    assert "spotMeta" in client.calls


def test_unified_account_without_positions_needs_no_spot_data(client_for):
    account = copy.deepcopy(UNIFIED)
    account["dexes"] = {name: STANDARD["dexes"]["cash"] for name in account["dexes"]}
    client = client_for(account)
    snap = client.get_snapshot(SAMPLE_ADDRESS, funding_days=0)
    assert snap.collateral == []
    assert "spotClearinghouseState" not in client.calls


@pytest.mark.parametrize(
    ("balance", "isolated", "maintenance", "ratio"),
    [
        ("1000", "0", "100", D(10)),
        ("1000", "500", "100", D(20)),  # isolated margin cannot back cross positions
        ("1000", "1000", "100", None),  # nothing left for cross positions
        ("0", "0", "0", None),
    ],
)
def test_collateral_pool_ratio(balance, isolated, maintenance, ratio):
    pool = CollateralPool(
        token="USDC", balance=D(balance), isolated_margin=D(isolated),
        cross_maintenance=D(maintenance), cross_notional=D(0), dexes=[""],
    )
    assert pool.ratio_pct == ratio


# --- outputs built on these calculations ------------------------------------------------


def test_summary_shows_collateral_for_unified_and_margin_per_dex_for_standard(client_for):
    unified = render(snapshot(client_for, UNIFIED))
    assert "COLLATERAL, USDC (backs DEX: main)" in unified
    assert "5.0% of available collateral" in unified
    assert "COLLATERAL, USDT0 (backs DEX: cash)" in unified
    assert "MARGIN," not in unified

    standard = render(snapshot(client_for, STANDARD))
    assert "MARGIN, main DEX" in standard
    assert "5.0% of cross account value" in standard
    assert "MARGIN, DEX xyz" in standard
    assert "COLLATERAL" not in standard


def _pos(distance):
    return {"coin": "BTC", "side": "LONG", "liquidation_distance_pct": distance, "liquidation_price": 1.0}


@pytest.mark.parametrize(
    ("distance", "emoji"),
    [(5.0, "🔴"), (9.99, "🔴"), (10.0, "🟠"), (24.9, "🟠"), (25.0, "🟢"), (46.7, "🟢"), (None, "🟢")],
)
def test_report_verdict_thresholds(distance, emoji):
    assert _verdict([_pos(distance)]).startswith(emoji)


def test_report_verdict_without_positions():
    assert _verdict([]).startswith("🟢")
