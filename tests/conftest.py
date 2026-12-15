"""Fixed Info API responses for tests, served through httpx.MockTransport.

The accounts are synthetic, with round numbers so that every expected value in the
tests can be checked by hand. The shapes match real Info API responses. No test
touches the network: a request the fixtures do not cover fails the test.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from hyperliquid_risk_agent import HyperliquidInfoClient

# A made-up address. Any well-formed address works, since nothing reaches the API.
SAMPLE_ADDRESS = "0x1111111111111111111111111111111111111111"

PERP_DEXS = [None, {"name": "xyz", "fullName": "XYZ"}, {"name": "cash", "fullName": "dreamcash"}]

# Spot token index each perp DEX is margined in: USDC (0) for main and xyz, USDT0 for cash.
COLLATERAL_TOKEN = {"": 0, "xyz": 0, "cash": 268}

SPOT_META = {
    "tokens": [
        {"name": "USDC", "index": 0},
        {"name": "HYPE", "index": 150},
        {"name": "USDT0", "index": 268},
    ]
}


def position(coin, szi, entry, value, liq, lev, kind, margin_used, upnl="0"):
    return {
        "type": "oneWay",
        "position": {
            "coin": coin,
            "szi": szi,
            "entryPx": entry,
            "positionValue": value,
            "unrealizedPnl": upnl,
            "liquidationPx": liq,
            "leverage": {"type": kind, "value": lev},
            "marginUsed": margin_used,
        },
    }


def clearinghouse(account_value, notional, margin_used, cross_value, cross_maint, withdrawable, positions):
    return {
        "marginSummary": {
            "accountValue": account_value,
            "totalNtlPos": notional,
            "totalMarginUsed": margin_used,
        },
        "crossMarginSummary": {"accountValue": cross_value},
        "crossMaintenanceMarginUsed": cross_maint,
        "withdrawable": withdrawable,
        "assetPositions": positions,
    }


EMPTY_DEX = clearinghouse("0.0", "0.0", "0.0", "0.0", "0.0", "0.0", [])

# --- Standard account: each DEX margins separately ------------------------------------

STANDARD = {
    "mode": "default",
    "dexes": {
        # Account value 10,000, of which 1,000 is the isolated ETH margin, so the cross
        # account value is 9,000. Notional 25,000 + 5,000 = 30,000 -> 3x leverage.
        # Cross maintenance 450 / 9,000 = 5% (not 450 / 10,000 = 4.5%).
        "": clearinghouse(
            "10000.0", "30000.0", "3000.0", "9000.0", "450.0", "6000.0",
            [
                # Mark = 25,000 / 0.5 = 50,000; liquidation 30,000 -> 40% away.
                position("BTC", "0.5", "40000.0", "25000.0", "30000.0", 10, "cross", "2000.0", "5000.0"),
                # Mark = 5,000 / 2 = 2,500; liquidation 2,750 -> 10% away.
                position("ETH", "-2.0", "2600.0", "5000.0", "2750.0", 5, "isolated", "1000.0", "200.0"),
            ],
        ),
        # Notional 4,000 / account value 2,000 -> 2x; maintenance 80 / 2,000 = 4%.
        # Mark = 4,000 / 10 = 400; no liquidation price.
        "xyz": clearinghouse(
            "2000.0", "4000.0", "400.0", "2000.0", "80.0", "1600.0",
            [position("xyz:TSLA", "10.0", "380.0", "4000.0", None, 10, "cross", "400.0", "200.0")],
        ),
        "cash": EMPTY_DEX,
    },
    "spot": {"balances": []},
}

# --- Unified account: spot balances are the collateral ---------------------------------

UNIFIED = {
    "mode": "unifiedAccount",
    "dexes": {
        # The per-DEX account value (300) is not meaningful in unified mode.
        "": clearinghouse(
            "300.0", "30000.0", "2500.0", "300.0", "250.0", "0.0",
            [
                # Mark = 20,000 / 0.4 = 50,000; liquidation 40,000 -> 20% away.
                position("BTC", "0.4", "48000.0", "20000.0", "40000.0", 10, "cross", "2000.0", "800.0"),
                # Mark = 10,000 / 4 = 2,500; liquidation 2,000 -> 20% away.
                position("ETH", "4.0", "2400.0", "10000.0", "2000.0", 20, "isolated", "500.0", "400.0"),
            ],
        ),
        "xyz": EMPTY_DEX,
        # Mark = 2,000 / 1 = 2,000; liquidation 2,600 -> 30% away.
        "cash": clearinghouse(
            "50.0", "2000.0", "200.0", "50.0", "100.0", "0.0",
            [position("cash:GOLD", "-1.0", "2100.0", "2000.0", "2600.0", 10, "cross", "200.0", "100.0")],
        ),
    },
    # USDC pool: 5,500 - 500 isolated = 5,000 available; 250 / 5,000 = 5%;
    #            notional 30,000 / 5,500 = 5.4545x.
    # USDT0 pool: 1,000 available; 100 / 1,000 = 10%; notional 2,000 / 1,000 = 2x.
    # HYPE backs no DEX and is ignored.
    "spot": {
        "balances": [
            {"coin": "USDC", "token": 0, "total": "5500.0", "hold": "2500.0"},
            {"coin": "HYPE", "token": 150, "total": "3.0", "hold": "0.0"},
            {"coin": "USDT0", "token": 268, "total": "1000.0", "hold": "200.0"},
        ]
    },
}


def make_handler(account: dict, calls: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = body["type"]
        calls.append(kind)
        if kind == "perpDexs":
            data = PERP_DEXS
        elif kind == "userAbstraction":
            data = account["mode"]
        elif kind == "clearinghouseState":
            data = account["dexes"][body.get("dex", "")]
        elif kind == "spotClearinghouseState":
            data = account["spot"]
        elif kind == "meta":
            data = {"collateralToken": COLLATERAL_TOKEN[body.get("dex", "")]}
        elif kind == "spotMeta":
            data = SPOT_META
        else:
            raise AssertionError(f"unexpected Info API request: {body}")
        return httpx.Response(200, json=data)

    return handler


@pytest.fixture
def client_for() -> Callable[[dict], HyperliquidInfoClient]:
    """Build a client whose API answers come from one of the sample accounts above.

    The returned client has a `calls` list with the type of every request it made.
    """
    clients = []

    def build(account: dict) -> HyperliquidInfoClient:
        calls: list[str] = []
        client = HyperliquidInfoClient(transport=httpx.MockTransport(make_handler(account, calls)))
        client.calls = calls
        clients.append(client)
        return client

    yield build
    for c in clients:
        c.close()
