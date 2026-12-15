"""Command-line summary: `uv run hl-summary 0xYourAddress`."""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from decimal import Decimal

import httpx

from .info_client import AccountSnapshot, DexAccount, HyperliquidInfoClient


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
        f"  Maintenance margin  {_usd(m.maintenance_margin):>16}   ({m.maintenance_ratio_pct:.1f}% of account value)",
        f"  Withdrawable        {_usd(m.withdrawable):>16}",
        "",
    ]


def render(snap: AccountSnapshot) -> str:
    out = [f"Hyperliquid account {snap.address}", ""]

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
