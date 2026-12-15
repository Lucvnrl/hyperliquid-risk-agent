"""MCP server exposing read-only Hyperliquid risk tools.

Run with `uv run hl-mcp`. It speaks MCP over stdin/stdout, so an MCP client
(Claude Code, Claude Desktop, ...) launches it as a subprocess. Every tool is a
thin wrapper around HyperliquidInfoClient, which only calls the public Info API:
nothing here can place orders or move funds.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from typing_extensions import TypedDict

from .info_client import (
    MODE_PORTFOLIO_MARGIN,
    AccountSnapshot,
    CollateralPool,
    DexAccount,
    HyperliquidInfoClient,
    Position,
)

MAX_FUNDING_DAYS = 365

# httpx logs every request at INFO. Keep the server's stderr for real problems.
logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = MCPServer(
    name="hyperliquid-risk",
    instructions=(
        "Read-only risk monitoring for Hyperliquid perpetual futures accounts. "
        "All tools take a public wallet address (0x followed by 40 hex characters) and only "
        "read public data: they cannot trade, cancel orders or move funds. "
        "Hyperliquid has several perp DEXes: the main one plus builder-deployed (HIP-3) DEXes "
        "such as 'xyz'. Each DEX margins separately, and coins on builder DEXes carry the DEX "
        "prefix, e.g. 'xyz:TSLA'. All amounts are in USD (USDC)."
    ),
)

# Every tool only reads public data and has no side effects.
READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)


# --- output shapes (they become each tool's JSON output schema) --------------------


class PositionOut(TypedDict):
    dex: str  # "main" or a builder DEX name such as "xyz"
    coin: str
    side: str  # "LONG" or "SHORT"
    size: float  # absolute size in coins
    entry_price: float
    mark_price: float
    leverage: int
    margin_type: str  # "cross" or "isolated"
    position_value_usd: float
    unrealized_pnl_usd: float
    margin_used_usd: float
    liquidation_price: float | None
    liquidation_distance_pct: float | None


class PositionsOut(TypedDict):
    address: str
    position_count: int
    total_unrealized_pnl_usd: float
    positions: list[PositionOut]


class DexMarginOut(TypedDict):
    dex: str
    total_notional_usd: float
    margin_used_usd: float
    maintenance_margin_usd: float
    position_count: int
    # Standard mode only; null in unified mode, where per-DEX balances are not meaningful.
    account_value_usd: float | None
    account_leverage: float | None
    maintenance_margin_pct_of_cross_account_value: float | None
    withdrawable_usd: float | None


class CollateralOut(TypedDict):
    token: str
    balance: float
    isolated_margin: float
    available: float
    cross_maintenance: float
    maintenance_pct_of_available: float | None  # liquidation at 100; null = nothing available
    total_notional: float
    leverage: float
    dexes: list[str]


class AccountRiskOut(TypedDict):
    address: str
    account_mode: str
    notes: list[str]
    total_account_value_usd: float
    total_notional_usd: float
    overall_leverage: float
    collateral: list[CollateralOut]
    dexes: list[DexMarginOut]
    dexes_without_activity: list[str]
    closest_to_liquidation: PositionOut | None


class CoinFundingOut(TypedDict):
    coin: str
    net_usd: float  # negative = paid, positive = received
    payments: int


class FundingOut(TypedDict):
    address: str
    days: int
    payment_count: int
    net_usd: float
    by_coin: list[CoinFundingOut]


# --- tools ---------------------------------------------------------------------------


@mcp.tool(title="Hyperliquid open positions", annotations=READ_ONLY)
def get_positions(address: str) -> PositionsOut:
    """List every open perp position of a Hyperliquid wallet, across all perp DEXes.

    Use this when the user asks what positions they hold, how a specific position is doing
    (entry, mark, size, leverage, unrealized PnL), or how close individual positions are to
    liquidation. For an account-level view (margin, leverage, overall risk) use
    get_account_risk instead.

    Positions are sorted closest-to-liquidation first. liquidation_distance_pct is how far
    the mark price can move against the position before it is liquidated, in percent of the
    mark price; it is null when the position cannot be liquidated. Isolated positions are
    usually much closer to liquidation than cross ones.

    Args:
        address: Wallet address, 0x followed by 40 hex characters.
    """
    with _client() as client:
        dexes = _call(lambda: client.get_all_dex_accounts(address))
    positions = [_position_out(d, p) for d in dexes for p in d.positions]
    positions.sort(key=_liq_sort_key)
    return PositionsOut(
        address=address.lower(),
        position_count=len(positions),
        total_unrealized_pnl_usd=sum(p["unrealized_pnl_usd"] for p in positions),
        positions=positions,
    )


@mcp.tool(title="Hyperliquid account risk", annotations=READ_ONLY)
def get_account_risk(address: str) -> AccountRiskOut:
    """Summarize the liquidation risk of a Hyperliquid wallet: margin per perp DEX, account
    leverage, and the single position closest to liquidation.

    Use this first when the user asks how risky their account is, whether they are close to
    liquidation, how much margin or withdrawable balance they have, or what their leverage
    is. To list every position, use get_positions.

    How to read the margin depends on account_mode (see also 'notes'):
    - "unifiedAccount": spot balances are the collateral, shared by every DEX margined in
      the same token. Read 'collateral': one entry per token (e.g. USDC) with
      maintenance_pct_of_available, which liquidates cross positions at 100. Per-DEX
      account value and withdrawable are null because they are not meaningful.
    - "default"/"disabled" (standard): each DEX margins separately. Read 'dexes':
      maintenance_margin_pct_of_cross_account_value liquidates that DEX's cross positions
      at 100. 'collateral' is empty.
    - "portfolioMargin": spot and perps share margin with borrowing; the ratio is not
      computed, so rely on the positions' liquidation distances.
    'dexes' lists every DEX where the account has a balance or positions (main DEX always).
    For every mode, closest_to_liquidation uses Hyperliquid's own liquidation prices.

    Args:
        address: Wallet address, 0x followed by 40 hex characters.
    """
    with _client() as client:
        snap = _call(lambda: client.get_snapshot(address, funding_days=0))
    dexes = snap.dexes
    if snap.is_unified:
        shown = [d for d in dexes if d.is_main or d.positions]
        total_value = sum((c.balance for c in snap.collateral), Decimal(0))
    else:
        shown = [d for d in dexes if d.is_main or not d.is_empty]
        total_value = sum((d.margin.account_value for d in dexes), Decimal(0))
    positions = [_position_out(d, p) for d in dexes for p in d.positions]
    liquidatable = [p for p in positions if p["liquidation_distance_pct"] is not None]
    total_notional = sum((d.margin.total_notional for d in dexes), Decimal(0))
    return AccountRiskOut(
        address=address.lower(),
        account_mode=snap.mode,
        notes=_mode_notes(snap),
        total_account_value_usd=float(total_value),
        total_notional_usd=float(total_notional),
        overall_leverage=round(float(total_notional / total_value), 2) if total_value > 0 else 0.0,
        collateral=[_collateral_out(c) for c in snap.collateral],
        dexes=[_dex_margin_out(d, unified=snap.is_unified) for d in shown],
        dexes_without_activity=[d.dex for d in dexes if d not in shown],
        closest_to_liquidation=min(liquidatable, key=_liq_sort_key, default=None),
    )


@mcp.tool(title="Hyperliquid funding payments", annotations=READ_ONLY)
def get_funding(address: str, days: int = 7) -> FundingOut:
    """Total funding a Hyperliquid wallet paid or received per coin over the last N days.

    Use this when the user asks how much funding they paid or earned, which positions cost
    them the most to hold, or about the carrying cost of their positions. Funding is paid
    hourly between longs and shorts on perps; it does not include trading fees or realized
    PnL.

    Amounts are from the account's point of view: negative means paid, positive means
    received. by_coin is sorted from most paid to most received. Covers every perp DEX.

    Args:
        address: Wallet address, 0x followed by 40 hex characters.
        days: Lookback window in days, from 1 to 365. Defaults to 7.
    """
    if not 1 <= days <= MAX_FUNDING_DAYS:
        raise ToolError(f"days must be between 1 and {MAX_FUNDING_DAYS}, got {days}.")
    with _client() as client:
        payments = _call(lambda: client.get_funding(address, days))
    net: dict[str, Decimal] = defaultdict(Decimal)
    count: dict[str, int] = defaultdict(int)
    for f in payments:
        net[f.coin] += f.usdc
        count[f.coin] += 1
    return FundingOut(
        address=address.lower(),
        days=days,
        payment_count=len(payments),
        net_usd=float(sum(net.values(), Decimal(0))),
        by_coin=[
            CoinFundingOut(coin=c, net_usd=float(v), payments=count[c])
            for c, v in sorted(net.items(), key=lambda kv: kv[1])
        ],
    )


# --- helpers ---------------------------------------------------------------------------


@contextmanager
def _client() -> Iterator[HyperliquidInfoClient]:
    # One client per call: tool calls run in worker threads, so they share nothing.
    with HyperliquidInfoClient() as client:
        yield client


def _call(fn: Callable[[], object]):
    """Turn expected failures into ToolError, whose message the model gets to read."""
    try:
        return fn()
    except ValueError as e:  # bad address
        raise ToolError(str(e)) from e
    except httpx.HTTPError as e:
        raise ToolError(f"Request to the Hyperliquid API failed: {e}") from e


def _mode_notes(snap: AccountSnapshot) -> list[str]:
    if snap.is_unified:
        return ["Unified account: spot balances are the collateral for perp positions; "
                "total_account_value_usd is the sum of the collateral balances in use."]
    if snap.mode == MODE_PORTFOLIO_MARGIN:
        return ["Portfolio margin account: margin is shared across spot and perps with "
                "borrowing. Per-DEX figures understate the collateral and the portfolio "
                "margin ratio is not computed; use the positions' liquidation distances."]
    if not snap.is_standard:
        return [f"Unrecognized account mode {snap.mode!r}: per-DEX margin may not reflect "
                "the real collateral."]
    return []


def _dex_name(d: DexAccount) -> str:
    return "main" if d.is_main else d.dex


def _collateral_out(c: CollateralPool) -> CollateralOut:
    ratio = c.ratio_pct
    return CollateralOut(
        token=c.token,
        balance=float(c.balance),
        isolated_margin=float(c.isolated_margin),
        available=float(c.available),
        cross_maintenance=float(c.cross_maintenance),
        maintenance_pct_of_available=None if ratio is None else round(float(ratio), 2),
        total_notional=float(c.cross_notional),
        leverage=round(float(c.leverage), 2),
        dexes=["main" if d == "" else d for d in c.dexes],
    )


def _position_out(d: DexAccount, p: Position) -> PositionOut:
    dist = p.liq_distance_pct
    return PositionOut(
        dex=_dex_name(d),
        coin=p.coin,
        side=p.side,
        size=float(abs(p.size)),
        entry_price=float(p.entry_price),
        mark_price=float(p.mark_price),
        leverage=p.leverage,
        margin_type=p.margin_type,
        position_value_usd=float(p.position_value),
        unrealized_pnl_usd=float(p.unrealized_pnl),
        margin_used_usd=float(p.margin_used),
        liquidation_price=None if p.liquidation_price is None else float(p.liquidation_price),
        liquidation_distance_pct=None if dist is None else round(float(dist), 2),
    )


def _dex_margin_out(d: DexAccount, unified: bool) -> DexMarginOut:
    m = d.margin
    return DexMarginOut(
        dex=_dex_name(d),
        total_notional_usd=float(m.total_notional),
        margin_used_usd=float(m.total_margin_used),
        maintenance_margin_usd=float(m.maintenance_margin),
        position_count=len(d.positions),
        account_value_usd=None if unified else float(m.account_value),
        account_leverage=None if unified else round(float(m.account_leverage), 2),
        maintenance_margin_pct_of_cross_account_value=(
            None if unified else round(float(m.maintenance_ratio_pct), 2)
        ),
        withdrawable_usd=None if unified else float(m.withdrawable),
    )


def _liq_sort_key(p: PositionOut) -> float:
    dist = p["liquidation_distance_pct"]
    return float("inf") if dist is None else dist


def main() -> None:
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
