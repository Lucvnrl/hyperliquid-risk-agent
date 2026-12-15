"""Command-line summary: `uv run hl-summary 0xYourAddress`."""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from decimal import Decimal

import httpx

from .info_client import (
    MODE_PORTFOLIO_MARGIN,
    AccountSnapshot,
    CollateralPool,
    DexAccount,
    HyperliquidInfoClient,
)


def _usd(x: Decimal) -> str:
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


def _px(x: Decimal | None) -> str:
    if x is None:
        return "-"
    # Show more decimals for low-priced coins.
    return f"{x:,.2f}" if abs(x) >= 1 else f"{x:.6g}"


def _dex_label(d: DexAccount) -> str:
    return "main DEX" if d.is_main else f"DEX {d.dex}"


def _margin_block(d: DexAccount) -> list[str]:
    m = d.margin
    return [
        f"MARGIN, {_dex_label(d)}",
        f"  Account value       {_usd(m.account_value):>16}",
        f"  Total notional      {_usd(m.total_notional):>16}   ({m.account_leverage:.2f}x account leverage)",
        f"  Margin used         {_usd(m.total_margin_used):>16}",
        f"  Maintenance margin  {_usd(m.maintenance_margin):>16}   ({m.maintenance_ratio_pct:.1f}% of cross account value; liquidation at 100%)",
        f"  Withdrawable        {_usd(m.withdrawable):>16}",
        "",
    ]


def _pool_block(pool: CollateralPool) -> list[str]:
    ratio = pool.ratio_pct
    ratio_txt = f"{ratio:.1f}% of available collateral" if ratio is not None else "no collateral available"
    dexes = ", ".join("main" if d == "" else d for d in pool.dexes)
    return [
        f"COLLATERAL, {pool.token} (backs DEX: {dexes})",
        f"  Balance             {_usd(pool.balance):>16}",
        f"  Isolated margin     {_usd(pool.isolated_margin):>16}",
        f"  Cross maintenance   {_usd(pool.cross_maintenance):>16}   ({ratio_txt}; liquidation at 100%)",
        f"  Total notional      {_usd(pool.cross_notional):>16}   ({pool.leverage:.2f}x leverage)",
        "",
    ]


def _margin_section(snap: AccountSnapshot) -> list[str]:
    if snap.is_unified:
        # Spot balances are the collateral, shared by every DEX margined in that token.
        # The per-DEX perp balances are not meaningful, so show the pools instead.
        out = ["Account mode: unified. Spot balances are the collateral for perp positions.", ""]
        for pool in snap.collateral:
            out += _pool_block(pool)
        if not snap.collateral:
            out += ["No perp positions, so no collateral in use.", ""]
        idle = [d.dex for d in snap.dexes if not d.is_main and not d.positions]
        if idle:
            out += [f"No positions on the other {len(idle)} perp DEXes ({', '.join(idle)}).", ""]
        return out

    out = []
    if snap.mode == MODE_PORTFOLIO_MARGIN:
        out += ["NOTE: portfolio margin account. Margin is shared across spot and perps with",
                "borrowing, so the per-DEX figures below understate the collateral. The",
                "portfolio margin ratio is not computed; liquidation prices come from Hyperliquid.", ""]
    elif not snap.is_standard:
        out += [f"NOTE: unrecognized account mode {snap.mode!r}; per-DEX margin may not reflect the real collateral.", ""]

    # Each perp DEX margins separately. Always show the main DEX; show the others
    # only where the account has a balance or positions.
    empty = []
    for d in snap.dexes:
        if d.is_main or not d.is_empty:
            out += _margin_block(d)
        else:
            empty.append(d.dex)
    if empty:
        out += [f"No balance or positions on the other {len(empty)} perp DEXes ({', '.join(empty)}).", ""]
    return out


def render(snap: AccountSnapshot) -> str:
    out = [f"Hyperliquid account {snap.address}", ""]
    out += _margin_section(snap)

    out.append(f"POSITIONS ({len(snap.positions)})")
    if snap.positions:
        headers = ["Coin", "Side", "Size", "Entry", "Mark", "Lev", "uPnL", "Liq px", "To liq"]
        rows = []
        for p in sorted(snap.positions, key=lambda p: p.position_value, reverse=True):
            dist = p.liq_distance_pct
            rows.append([
                p.coin,
                p.side,
                f"{abs(p.size):,.4f}",
                _px(p.entry_price),
                _px(p.mark_price),
                f"{p.leverage}x {p.margin_type}",
                _usd(p.unrealized_pnl),
                _px(p.liquidation_price),
                f"{dist:.1f}%" if dist is not None else "-",
            ])
        out.extend(_table(headers, rows, left_aligned=2))
        total_upnl = sum((p.unrealized_pnl for p in snap.positions), Decimal(0))
        out.append(f"  Total unrealized PnL: {_usd(total_upnl)}")
    else:
        out.append("  No open positions.")
    out.append("")

    # Funding: the API reports the amount from the account's view, so negative = paid.
    by_coin: dict[str, Decimal] = defaultdict(Decimal)
    for f in snap.funding:
        by_coin[f.coin] += f.usdc
    net = sum(by_coin.values(), Decimal(0))
    out.append(f"FUNDING, LAST {snap.funding_window_days} DAYS ({len(snap.funding)} payments)")
    rows = [[coin, _usd(amt)] for coin, amt in sorted(by_coin.items(), key=lambda kv: kv[1])]
    label = "net paid" if net < 0 else "net received" if net > 0 else "none"
    rows.append(["Total", f"{_usd(net)}  ({label})"])
    out.extend(_table(["Coin", "Amount"], rows, left_aligned=1))
    return "\n".join(out)


def _table(headers: list[str], rows: list[list[str]], left_aligned: int) -> list[str]:
    """Format rows as columns sized to their widest cell. The first `left_aligned` columns align left."""
    widths = [max(len(r[i]) for r in [headers, *rows]) for i in range(len(headers))]

    def fmt(cells: list[str]) -> str:
        return "  " + "  ".join(
            c.ljust(w) if i < left_aligned else c.rjust(w)
            for i, (c, w) in enumerate(zip(cells, widths))
        )

    return [fmt(headers), *map(fmt, rows)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Hyperliquid risk summary.")
    parser.add_argument("address", help="Wallet address (0x...)")
    parser.add_argument("--days", type=int, default=7, help="Funding lookback window in days (default: 7)")
    args = parser.parse_args(argv)

    try:
        with HyperliquidInfoClient() as client:
            snap = client.get_snapshot(args.address, funding_days=args.days)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except httpx.HTTPError as e:
        print(f"error: request to Hyperliquid failed: {e}", file=sys.stderr)
        return 1

    print(render(snap))
    return 0


if __name__ == "__main__":
    sys.exit(main())
