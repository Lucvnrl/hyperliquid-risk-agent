# hyperliquid-risk-agent

An MCP server that lets Claude explain the liquidation risk of a Hyperliquid perp account, in plain language. It's read-only.

I trade perps on Hyperliquid, across the main exchange and the builder-deployed (HIP-3) perp DEXs. I wanted an agent that could tell me my *real* risk without me opening each venue. That means how far each position is from liquidation, what actually backs it, and what funding is costing me.

## Demo

<!-- TODO: add a screenshot of the risk_report output in Claude Code -->
![risk_report output in Claude Code](docs/risk-report.png)

Running `/mcp__hyperliquid-risk__risk_report 0x…` in Claude Code always returns the same structure. This example uses sample data:

> 🟠 **Moderate risk**: closest to liquidation is ETH LONG, 14.2% from its liquidation price (2,145.00).
>
> | Asset | Side | Size | Leverage | To liquidation |
> |---|---|---:|---|---:|
> | ETH | LONG | 3.00 | 10x isolated | 14.2% |
> | xyz:TSLA | LONG | 4.00 | 5x cross | 38.5% |
> | BTC | SHORT | 0.05 | 5x cross | 61.8% |
>
> **Funding, last 7 days**: net -$4.12 (paid). ETH -$3.05, xyz:TSLA -$1.40, BTC +$0.33.
>
> **Watch points**
> - ETH is isolated at 10x: a 14% drop liquidates it, and the cross balance does not back it.
> - Cross positions are backed by USDC at 2.3x effective leverage, far from the 100% maintenance threshold.
> - ETH funding is the main holding cost this week.

The verdict color comes from the closest liquidation distance: 🔴 under 10%, 🟠 under 25%, 🟢 otherwise.

## How it works

```mermaid
flowchart LR
    U[User] -->|question or /risk_report| C[Claude]
    C -->|MCP over stdio| S[hyperliquid-risk<br/>MCP server]
    S -->|POST /info, public, read-only| H[Hyperliquid Info API]
```

| | Name | What it gives Claude |
|---|---|---|
| Tool | `get_account_risk(address)` | Margin and leverage per perp DEX or collateral token, plus the position closest to liquidation |
| Tool | `get_positions(address)` | Every open position on every perp DEX, closest to liquidation first |
| Tool | `get_funding(address, days)` | Net funding paid or received per coin over the window |
| Prompt | `risk_report(address, days)` | The fixed-format report above. The server computes the verdict, table and funding, and the model writes only the watch points |

Claude decides on its own when to call a tool. The prompt is invoked by the user and fixes the answer format.

## Design choices

- **Read-only by design.** The server only calls Hyperliquid's public Info API. There's no API key and no private key, so it can't trade or move funds. Every tool also declares `readOnlyHint: true` and `destructiveHint: false`, so MCP clients know they're safe to call.
- **Tool descriptions written for the model.** Each description says when to use the tool, when to use another one instead, and how to read the fields (units, sign of funding, what 100% maintenance means). Outputs are typed, with a JSON schema.
- **Numbers computed in code, not by the model.** The money math uses `Decimal`. The report's verdict and tables are filled in on the server, so the color and figures never depend on the model.
- **Errors the model can read.** A bad address, an out-of-range window or an API failure comes back as a clear message, not a stack trace. Rate-limited requests (HTTP 429) are retried with backoff.

## What I learned

The first version reported one of my accounts at **about 16x leverage**, with a small account value. Hyperliquid's own liquidation price for the same position was almost 50% away. Both can't be true.

I went back to Hyperliquid's documentation on account modes. My account was a **unified account**. In that mode, the spot balance of the collateral token (here USDC) backs the perp positions, and the per-DEX perp balances that I was reading are "not meaningful". The real collateral was several times larger than what the tool showed.

The fix was to read the account mode first. For unified accounts, the server now groups DEXs by collateral token and applies Hyperliquid's unified ratio:
`cross maintenance / (spot balance - isolated margin)`, which liquidates at 100%. The docs don't state the threshold. So I checked it against the live account: solving for the price where the ratio hits 100% gave a liquidation price **within $1 of Hyperliquid's own**. The real leverage was about 2x, not 16x.

What I took from it: an agent that sounds confident about a wrong number is worse than none. Cross-checking one figure against an independent one (here, the exchange's liquidation price) is what caught it.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and [Claude Code](https://claude.com/claude-code).

```sh
git clone https://github.com/Lucvnrl/hyperliquid-risk-agent.git
cd hyperliquid-risk-agent
uv sync

# Register the MCP server with Claude Code (use the absolute path of the clone)
claude mcp add hyperliquid-risk -- uv --directory /absolute/path/to/hyperliquid-risk-agent run hl-mcp
```

Then ask Claude *"Am I at risk of liquidation on 0x…?"*, or run `/mcp__hyperliquid-risk__risk_report`.

There's also a plain terminal summary, without Claude:

```sh
uv run hl-summary 0xYourWalletAddress --days 30
```

## Tests

```sh
uv run pytest
```

There are 26 tests covering leverage, liquidation distance, the unified collateral ratio, the standard maintenance % and the report verdict. They run against fixed, synthetic API responses, so they never call the network.

## Project structure

```
src/hyperliquid_risk_agent/
  info_client.py   Read-only Info API client and the risk calculations
  server.py        MCP server: 3 tools and the risk_report prompt
  cli.py           hl-summary terminal output
tests/
  conftest.py      Sample API responses, served through httpx.MockTransport
  test_calculations.py
```
