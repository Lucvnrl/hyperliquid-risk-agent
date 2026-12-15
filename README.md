# hyperliquid-risk-agent

A **read-only** risk monitor for Hyperliquid perp positions. It uses only the public
Info API (`POST https://api.hyperliquid.xyz/info`). It needs no API key and no private key, so it cannot trade or move funds.

## Usage

```sh
uv sync
uv run hl-summary 0xYourWalletAddress           # funding over the last 7 days
uv run hl-summary 0xYourWalletAddress --days 30
```

It prints:

- **Margin**, one block per perp DEX (the main DEX, plus any builder-deployed HIP-3 DEX
  such as `xyz` where the account has a balance or positions): account value, total notional and account leverage, margin used, maintenance margin as a % of account value, and withdrawable balance
- **Positions** across all DEXes: coin (HIP-3 coins carry their DEX prefix, e.g. `xyz:TSLA`), side, size, entry and mark price, leverage, unrealized PnL, liquidation price, and the % distance to liquidation
- **Funding**: net funding per coin over the window. Negative means paid, positive means received.

### Account modes

Hyperliquid accounts have a margin mode, which changes what backs perp positions:

- **Standard** (`default`/`disabled`): each perp DEX has its own balance and margins
  separately. The summary shows one margin block per DEX; the maintenance % is cross
  maintenance over cross account value, and cross positions liquidate at 100%.
- **Unified** (`unifiedAccount`): spot balances are the collateral, shared by every DEX
  margined in the same token (USDC for the main DEX and `xyz`, USDT0 for `cash`, ...). Per-DEX
  perp balances are not meaningful, so the summary shows one collateral block per token,
  with Hyperliquid's unified ratio: cross maintenance / (spot balance - isolated margin),
  liquidation at 100%.
- **Portfolio margin** (`portfolioMargin`): spot and perps share margin with borrowing.
  The portfolio margin ratio is not computed yet; the summary flags it, and liquidation
  prices still come from Hyperliquid.

## As an MCP server

`uv run hl-mcp` starts an MCP server over stdio with three read-only tools:

| Tool | Use it for |
|---|---|
| `get_account_risk(address)` | Margin per perp DEX, leverage, and the position closest to liquidation |
| `get_positions(address)` | Every open position on every DEX, closest to liquidation first |
| `get_funding(address, days=7)` | Net funding paid or received per coin (negative = paid) |

It also offers one prompt, `risk_report(address, days=7)`: a report that always has the same
format: a verdict line colored by the closest liquidation distance (🔴 under 10%,
🟠 under 25%, 🟢 otherwise), a positions table, funding over the period, and watch points.
The server fetches the data and fills in the verdict, table and funding; the model writes only
the watch points. In Claude Code, run it as `/mcp__hyperliquid-risk__risk_report`.

Register it with Claude Code:

```sh
claude mcp add hyperliquid-risk -- uv --directory /path/to/hyperliquid-risk-agent run hl-mcp
```

## As a library

```python
from hyperliquid_risk_agent import HyperliquidInfoClient

with HyperliquidInfoClient() as client:
    snap = client.get_snapshot("0x...")
    for p in snap.positions:            # all DEXes
        print(p.coin, p.side, p.liq_distance_pct)
    for d in snap.dexes:                # per-DEX margin; d.dex == "" is the main DEX
        print(d.dex or "main", d.margin.account_value)
```

## Development

```sh
uv sync          # includes the dev dependencies (pytest)
uv run pytest
```

The tests use fixed sample API responses (`tests/conftest.py`) and never call the network.
