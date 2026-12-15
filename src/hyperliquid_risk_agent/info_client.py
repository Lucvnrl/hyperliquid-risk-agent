"""Read-only client for Hyperliquid's public Info API.

Every request is an unauthenticated POST to https://api.hyperliquid.xyz/info
with a JSON body like {"type": "...", "user": "0x..."}. No API key or private
key is involved, so this module cannot place orders or move funds.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from decimal import Decimal

import httpx

MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"

# userFunding returns at most this many rows per request.
FUNDING_PAGE_LIMIT = 500

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _dec(value: str | float | int | None) -> Decimal | None:
    """The API sends numbers as strings. Convert them to Decimal so money math is exact."""
    return None if value is None else Decimal(str(value))


@dataclass(frozen=True)
class Position:
    coin: str
    size: Decimal  # signed: positive = long, negative = short
    entry_price: Decimal
    leverage: int
    margin_type: str  # "cross" or "isolated"
    position_value: Decimal  # notional value at the current mark price
    unrealized_pnl: Decimal
    liquidation_price: Decimal | None  # None when the account cannot be liquidated
    margin_used: Decimal

    @property
    def side(self) -> str:
        return "LONG" if self.size > 0 else "SHORT"

    @property
    def mark_price(self) -> Decimal:
        # The API doesn't return the mark price here, but notional / |size| equals it.
        return self.position_value / abs(self.size)

    @property
    def liq_distance_pct(self) -> Decimal | None:
        """How far the price can move against the position before liquidation, in %."""
        if self.liquidation_price is None:
            return None
        return abs(self.mark_price - self.liquidation_price) / self.mark_price * 100


@dataclass(frozen=True)
class MarginSummary:
    account_value: Decimal
    total_notional: Decimal
    total_margin_used: Decimal
    maintenance_margin: Decimal  # cross-margin maintenance requirement
    withdrawable: Decimal

    @property
    def account_leverage(self) -> Decimal:
        return self.total_notional / self.account_value if self.account_value else Decimal(0)

    @property
    def maintenance_ratio_pct(self) -> Decimal:
        """Maintenance margin / account value. Cross positions are liquidated near 100%."""
        if not self.account_value:
            return Decimal(0)
        return self.maintenance_margin / self.account_value * 100


@dataclass(frozen=True)
class FundingPayment:
    time_ms: int
    coin: str
    usdc: Decimal  # signed, from the account's view: negative = paid, positive = received
    funding_rate: Decimal
    size: Decimal


# The main Hyperliquid perp DEX has no name. The API calls it "" (or null in perpDexs).
MAIN_DEX = ""


@dataclass(frozen=True)
class DexAccount:
    """Positions and margin on one perp DEX. Each DEX has its own clearinghouse and margin."""

    dex: str  # MAIN_DEX ("") for the main DEX, otherwise a builder DEX name such as "xyz"
    positions: list[Position]
    margin: MarginSummary

    @property
    def is_main(self) -> bool:
        return self.dex == MAIN_DEX

    @property
    def is_empty(self) -> bool:
        return not self.positions and not self.margin.account_value


@dataclass(frozen=True)
class AccountSnapshot:
    address: str
    dexes: list[DexAccount]  # main DEX first, then builder DEXes in perpDexs order
    funding: list[FundingPayment]
    funding_window_days: int

    @property
    def positions(self) -> list[Position]:
        """Open positions across all DEXes."""
        return [p for d in self.dexes for p in d.positions]

    @property
    def margin(self) -> MarginSummary:
        """Margin on the main DEX. See `dexes` for the others."""
        return next(d.margin for d in self.dexes if d.is_main)


class HyperliquidInfoClient:
    """Thin wrapper around the /info endpoint. Use it as a context manager."""

    def __init__(self, base_url: str = MAINNET_INFO_URL, timeout: float = 10.0) -> None:
        self._url = base_url
        self._http = httpx.Client(timeout=timeout)

    def __enter__(self) -> HyperliquidInfoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _post(self, payload: dict) -> object:
        resp = self._http.post(self._url, json=payload)
        resp.raise_for_status()
        return resp.json()

    # --- raw endpoints --------------------------------------------------

    def perp_dexs(self) -> list[str]:
        """Names of all perp DEXes, main DEX ("") first."""
        return [MAIN_DEX if d is None else d["name"] for d in self._post({"type": "perpDexs"})]

    def clearinghouse_state(self, address: str, dex: str = MAIN_DEX) -> dict:
        """Perp positions and margin state of the account on one DEX."""
        payload = {"type": "clearinghouseState", "user": validate_address(address)}
        if dex:
            payload["dex"] = dex
        return self._post(payload)

    def user_funding(self, address: str, start_ms: int, end_ms: int | None = None) -> list[dict]:
        """All funding rows in [start_ms, end_ms], following pagination."""
        address = validate_address(address)
        end_ms = end_ms if end_ms is not None else _now_ms()
        rows: list[dict] = []
        seen: set[tuple[int, str]] = set()
        cursor = start_ms
        while True:
            page = self._post(
                {"type": "userFunding", "user": address, "startTime": cursor, "endTime": end_ms}
            )
            new = [r for r in page if (r["time"], r["delta"]["coin"]) not in seen]
            for r in new:
                seen.add((r["time"], r["delta"]["coin"]))
            rows.extend(new)
            # A short page is the last page. If a full page adds nothing new, stop to avoid looping.
            if len(page) < FUNDING_PAGE_LIMIT or not new:
                break
            # Several coins can share a timestamp, so restart *at* the last timestamp
            # (not +1) and let the `seen` set drop the duplicates.
            cursor = page[-1]["time"]
        return rows

    # --- parsed, typed views -----------------------------------------------

    def get_dex_account(self, address: str, dex: str = MAIN_DEX) -> DexAccount:
        state = self.clearinghouse_state(address, dex)
        positions = [_parse_position(ap["position"]) for ap in state["assetPositions"]]
        ms = state["marginSummary"]
        margin = MarginSummary(
            account_value=_dec(ms["accountValue"]),
            total_notional=_dec(ms["totalNtlPos"]),
            total_margin_used=_dec(ms["totalMarginUsed"]),
            maintenance_margin=_dec(state["crossMaintenanceMarginUsed"]),
            withdrawable=_dec(state["withdrawable"]),
        )
        return DexAccount(dex=dex, positions=positions, margin=margin)

    def get_all_dex_accounts(self, address: str) -> list[DexAccount]:
        """One DexAccount per perp DEX, main DEX first. Includes DEXes where the account is empty."""
        return [self.get_dex_account(address, dex) for dex in self.perp_dexs()]

    def get_funding(self, address: str, days: int = 7) -> list[FundingPayment]:
        start = _now_ms() - days * 24 * 60 * 60 * 1000
        return [
            FundingPayment(
                time_ms=r["time"],
                coin=r["delta"]["coin"],
                usdc=_dec(r["delta"]["usdc"]),
                funding_rate=_dec(r["delta"]["fundingRate"]),
                size=_dec(r["delta"]["szi"]),
            )
            for r in self.user_funding(address, start)
        ]

    def get_snapshot(self, address: str, funding_days: int = 7) -> AccountSnapshot:
        return AccountSnapshot(
            address=address,
            dexes=self.get_all_dex_accounts(address),
            funding=self.get_funding(address, funding_days),
            funding_window_days=funding_days,
        )


def _parse_position(p: dict) -> Position:
    return Position(
        coin=p["coin"],
        size=_dec(p["szi"]),
        entry_price=_dec(p["entryPx"]),
        leverage=int(p["leverage"]["value"]),
        margin_type=p["leverage"]["type"],
        position_value=_dec(p["positionValue"]),
        unrealized_pnl=_dec(p["unrealizedPnl"]),
        liquidation_price=_dec(p.get("liquidationPx")),
        margin_used=_dec(p["marginUsed"]),
    )


def validate_address(address: str) -> str:
    if not _ADDRESS_RE.match(address):
        raise ValueError(f"Not a valid 0x address: {address!r}")
    return address.lower()


def _now_ms() -> int:
    return int(time.time() * 1000)
