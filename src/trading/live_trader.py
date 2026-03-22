"""
Live Trading Orchestrator
==========================
Coordinates three concurrent data streams:

  1. ChainlinkStream  — polls Chainlink BTC/USD every N seconds during
                        the first 60 s of each 5-min candle.
  2. PolymarketBookWatcher — streams live Yes/No prices from the CLOB.
  3. CandleTimer      — tracks which 5-min candle we're in and fires
                        events at candle open, signal-window close, and candle close.

Decision logic (runs once per candle, inside the signal window):
  ┌─────────────────────────────────────────────────────────────────┐
  │ 1. Record the Chainlink open price at candle start.             │
  │ 2. During the signal window (0–60 s), track max up / down move. │
  │ 3. At signal-window close:                                      │
  │    a. Determine if a threshold signal fired.                    │
  │    b. Look up the estimated accuracy for that threshold.        │
  │    c. Read the current Yes / No ask price from Polymarket.      │
  │    d. Compute Kelly fraction → size the bet.                    │
  │    e. If edge > min_edge AND accuracy > min_accuracy:           │
  │         → place the order (or log it in dry_run mode).          │
  └─────────────────────────────────────────────────────────────────┘

Kelly Criterion reminder:
  f* = p - (1-p)/b
  where p = estimated win probability, b = net odds = (1-price)/price
  We use half-Kelly and cap at max_kelly_fraction for safety.
"""

from __future__ import annotations

import asyncio
import csv
import json
import math
import os
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import pandas as pd
import yaml
from dotenv import load_dotenv

from src.data.chainlink_feed import ChainlinkFeed, ChainlinkStream, PricePoint
from src.data.polymarket_client import (
    BookSnapshot,
    MarketInfo,
    PolymarketBookWatcher,
    PolymarketTrader,
    get_5min_market_by_end_ts,
    get_market_resolution,
)

load_dotenv()

# ── Config helpers ────────────────────────────────────────────────────────────

def load_config(path: str = "config.yaml") -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def load_signals(results_path: str = "results/momentum_analysis.json") -> pd.DataFrame:
    """Load the pre-computed analysis signals from the analysis phase."""
    p = Path(results_path)
    if not p.exists():
        raise FileNotFoundError(
            f"Signal file not found: {p}\n"
            "Run  python scripts/run_analysis.py  first."
        )
    return pd.read_json(p)


# ── Polymarket fee ────────────────────────────────────────────────────────────

def polymarket_fee_factor(price: float) -> float:
    """
    Polymarket crypto fee as a fraction of gross contracts.

    Formula: fee_usdc = contracts * price * 0.25 * (price * (1-price))^2
    Fee is taken by reducing contracts, so:
      contract_reduction = fee_usdc / price = contracts * 0.25 * (price*(1-price))^2
      fee_factor = contract_reduction / contracts = 0.25 * (price*(1-price))^2
    """
    return 0.25 * (price * (1 - price)) ** 2


# ── Kelly ─────────────────────────────────────────────────────────────────────

def kelly_fraction(win_prob: float, price_cents: float) -> float:
    """
    Kelly fraction adjusted for Polymarket crypto fee.

    Net contracts per dollar spent = (1 - fee_factor) / price
    Net profit if win per dollar bet = (1 - fee_factor) / price - 1 = b
    f* = (b*p - (1-p)) / b
    """
    if price_cents <= 0 or price_cents >= 100:
        return 0.0
    price = price_cents / 100.0
    fee_factor = polymarket_fee_factor(price)
    b = (1 - fee_factor) / price - 1
    if b <= 0:
        return 0.0
    f = (b * win_prob - (1 - win_prob)) / b
    return max(0.0, f)


def edge(win_prob: float, price_cents: float) -> float:
    """
    Fee-adjusted fractional edge = EV per dollar spent - 1.
    EV per dollar = win_prob * (1 - fee_factor) / price
    """
    price = price_cents / 100.0
    fee_factor = polymarket_fee_factor(price)
    return win_prob * (1 - fee_factor) / price - 1


# ── Candle timer ──────────────────────────────────────────────────────────────

def seconds_to_next_5min() -> float:
    """How many seconds until the next 5-minute candle boundary."""
    now = datetime.now(timezone.utc)
    seconds_into_candle = (now.minute % 5) * 60 + now.second + now.microsecond / 1e6
    return 300.0 - seconds_into_candle


def seconds_into_current_candle() -> float:
    now = datetime.now(timezone.utc)
    return (now.minute % 5) * 60 + now.second + now.microsecond / 1e6


# ── Signal lookup ─────────────────────────────────────────────────────────────

def find_signal(
    signals: pd.DataFrame,
    direction: Literal["UP", "DOWN"],
    threshold: float,
) -> pd.Series | None:
    """Find the row in the signals table that matches direction + threshold."""
    match = signals[
        (signals["direction"] == direction) &
        (signals["threshold"] == threshold)
    ]
    return match.iloc[0] if len(match) > 0 else None


def best_signal_for_move(
    signals: pd.DataFrame,
    move_dollars: float,
    direction: Literal["UP", "DOWN"],
    min_accuracy: float = 0.58,
) -> pd.Series | None:
    """
    Given an observed move size and direction, find the highest-accuracy
    signal whose threshold is ≤ the observed move (i.e. the signal fired).
    """
    eligible = signals[
        (signals["direction"] == direction) &
        (signals["threshold"] <= move_dollars) &
        (signals["accuracy"] >= min_accuracy)
    ]
    if eligible.empty:
        return None
    return eligible.sort_values("accuracy", ascending=False).iloc[0]


# ── State for one candle ───────────────────────────────────────────────────────

@dataclass
class CandleState:
    open_price:    float | None = None
    max_up_move:   float = 0.0
    max_down_move: float = 0.0
    net_move:      float = 0.0
    signal_fired:  bool  = False
    trade_placed:  bool  = False
    prices:        list[PricePoint] = field(default_factory=list)

    def update(self, point: PricePoint) -> None:
        if self.open_price is None:
            self.open_price = point.price
        self.prices.append(point)
        move = point.price - self.open_price
        self.max_up_move   = max(self.max_up_move,  move)
        self.max_down_move = max(self.max_down_move, -move)
        self.net_move      = move


# ── Trade record ──────────────────────────────────────────────────────────────

@dataclass
class TradeRecord:
    timestamp:          str
    market:             str
    direction:          str        # "UP" or "DOWN"
    side:               str        # "YES" or "NO"
    price_cents:        float
    bet_usdc:           float
    gross_contracts:    float
    fee_contracts:      float
    net_contracts:      float
    candle_open_price:  float
    kelly_fraction:     float      = 0.0
    edge:               float      = 0.0
    accuracy:           float      = 0.0
    candle_close_price: float | None = None
    resolved_up:        bool  | None = None
    won:                bool  | None = None
    dry_run:            bool  = True
    order_id:           str   = ""


# ── Main trading loop ─────────────────────────────────────────────────────────

class LiveTrader:
    def __init__(self, config: dict, signals: pd.DataFrame):
        self.cfg     = config
        self.signals = signals
        self.tc      = config["trading"]
        self.cl      = config["chainlink"]

        self.dry_run     = self.tc.get("dry_run", True)
        self.min_acc     = self.tc.get("min_accuracy_threshold", 0.58)
        self.min_edge    = self.tc.get("min_edge", 0.03)
        self.max_kelly   = self.tc.get("max_kelly_fraction", 0.20)
        self.min_bet     = self.tc.get("min_bet_usdc", 1.0)
        self.signal_window = self.tc.get("signal_window_seconds", 60)

        self.trader: PolymarketTrader | None = None
        if not self.dry_run:
            self.trader = PolymarketTrader()

        self.bankroll_mode: str = self.tc.get("bankroll_mode", "fixed")
        self.bankroll: float = float(self.tc.get("bankroll") or 0)
        self._book_snapshot: BookSnapshot | None = None
        self._state = CandleState()
        self._market: MarketInfo | None = None
        self._pending_trade: TradeRecord | None = None
        self._chain_feed: ChainlinkFeed | None = None

        asset_cfg = config.get("asset", {})
        self._asset_name  = asset_cfg.get("name", "btc")
        self._slug_prefix = config.get("polymarket", {}).get("slug_prefix", "btc-updown-5m")
        self._trade_log_path = Path(f"logs/trades_{self._asset_name}.csv")

    # ── Kelly bet sizing ───────────────────────────────────────────────

    def _kelly_bet(self, sig: pd.Series, price_c: float) -> tuple[float, float]:
        """
        Compute USDC bet size using half-Kelly, capped at max_kelly_fraction.
        Returns (bet_usdc, fraction_used).
        """
        f = kelly_fraction(sig["accuracy"], price_c)
        f = min(f * 0.5, self.max_kelly)   # half-Kelly, capped
        return round(f * self.bankroll, 2), f

    # ── Book update callback ───────────────────────────────────────────

    def _on_book(self, snap: BookSnapshot) -> None:
        self._book_snapshot = snap

    # ── Price update callback ──────────────────────────────────────────

    def _on_price(self, point: PricePoint) -> None:
        self._state.update(point)

    # ── Trade decision ─────────────────────────────────────────────────

    def _evaluate_and_trade(self) -> None:
        state = self._state
        if state.open_price is None or state.trade_placed:
            return

        # Determine which direction had the larger first-minute move
        if state.max_up_move >= state.max_down_move:
            direction     = "UP"
            observed_move = state.max_up_move
        else:
            direction     = "DOWN"
            observed_move = state.max_down_move

        sig = best_signal_for_move(
            self.signals, observed_move, direction, self.min_acc
        )
        if sig is None:
            self._log(f"No qualifying signal  (move={observed_move:.1f}, dir={direction})")
            return

        # Get market price — must exist and be fresh (within the signal window)
        book = self._book_snapshot
        if book is None:
            self._log("No book snapshot — WebSocket never connected, skipping trade")
            return
        if book.timestamp < time.time() - self.signal_window:
            self._log("Book snapshot is stale — WebSocket disconnected mid-window, skipping trade")
            return

        # Determine side and price
        side = "YES" if direction == "UP" else "NO"
        price_c = book.yes_best_ask if side == "YES" else book.no_best_ask
        if price_c is None:
            self._log(f"No {side} bid available")
            return
        price_frac = price_c / 100.0
        bet_u, kf = self._kelly_bet(sig, price_c)
        e = edge(sig["accuracy"], price_c)
        if e < self.min_edge:
            self._log(f"Edge {e:.1%} < min {self.min_edge:.1%} — skipping")
            return
        if bet_u < self.min_bet:
            self._log("Bet too small — skipping")
            return

        fee_factor      = polymarket_fee_factor(price_frac)
        gross_contracts = bet_u / price_frac
        fee_contracts   = gross_contracts * fee_factor
        net_contracts   = gross_contracts - fee_contracts
        state.trade_placed = True
        # Store pending trade for outcome tracking at candle close
        self._pending_trade = TradeRecord(
            timestamp         = datetime.now(timezone.utc).isoformat(),
            market            = self._market.question if self._market else "",
            direction         = direction,
            side              = side,
            bet_usdc          = bet_u,
            price_cents       = price_c,
            gross_contracts   = gross_contracts,
            fee_contracts     = fee_contracts,
            net_contracts     = net_contracts,
            candle_open_price = state.open_price,
            kelly_fraction    = kf,
            edge              = e,
            accuracy          = sig["accuracy"],
            dry_run           = self.dry_run,
        )
        if self.dry_run:
            self._log(
                f"[DRY RUN] Would buy {side} for ${bet_u:.2f} @ {price_c:.1f}c"
                f" | kelly={kf:.3f} acc={sig['accuracy']:.1%} edge={e:.1%}"
                f"\n           [CURRENT MARKET] {self._market.question if self._market else ''}"
            )
        else:
            if side == "YES":
                resp = self.trader.buy_yes(self._market, bet_u, price_c)
            else:
                resp = self.trader.buy_no(self._market, bet_u, price_c)
            order_id = (resp or {}).get("orderID", "")
            self._pending_trade.order_id = order_id
            self._log(f"Trade placed for market '{self._market.question if self._market else ''}': {resp}")


    # ── Main loop ──────────────────────────────────────────────────────

    async def run(self) -> None:
        self._log("Starting live trader ...")
        if self.dry_run:
            self._log("DRY RUN mode — no real orders will be placed")

        # Resolve initial bankroll
        if not self.bankroll:
            if self.trader:
                self.bankroll = self.trader.get_usdc_balance()
            else:
                self.bankroll = 100.0   # dry-run default
        self._log(f"Bankroll: ${self.bankroll:.2f} USDC  (mode={self.bankroll_mode})")

        # Set up the Chainlink streamer (reused each candle)
        chain_stop = asyncio.Event()
        chain_stream = ChainlinkStream(
            on_price     = self._on_price,
            poll_seconds = self.cl.get("poll_interval_seconds", 5),
            rpc_url      = self.cl.get("polygon_rpc", "https://polygon-bor-rpc.publicnode.com"),
            feed_address = self.cl.get("feed_address"),
        )
        self._chain_feed = chain_stream.feed   # used to poll close price at candle end



        from src.data.polymarket_client import _next_candle_open_ts
        from dateutil import parser as date_parser

        # Double-buffer: always have current and next market ready
        current_market = None
        next_market = None
        current_end_ts = None
        next_end_ts = None

        # Pre-fetch the correct market for startup.
        # The slug uses the candle OPEN timestamp.
        # If we start inside the signal window, fetch the CURRENT candle's market.
        # Otherwise fetch the NEXT candle's market (normal waiting path).
        # Use a single clock snapshot so now_ts and secs_into_init can't straddle
        # a 5-minute boundary and produce contradictory first_end_ts / init_fetch_ts.
        _init_now = datetime.now(timezone.utc)
        now_ts = int(_init_now.timestamp())
        offset = (300 - (now_ts % 300))
        first_end_ts = now_ts + offset
        secs_into_init = (_init_now.minute % 5) * 60 + _init_now.second + _init_now.microsecond / 1e6
        if secs_into_init < self.signal_window:
            init_fetch_ts = first_end_ts - 300  # current candle's open timestamp
        else:
            init_fetch_ts = first_end_ts        # next candle's open timestamp
        current_market = None
        current_end_ts = init_fetch_ts - 300   # placeholder; first real value set at swap
        next_market = get_5min_market_by_end_ts(init_fetch_ts, self._slug_prefix)
        next_end_ts = init_fetch_ts

        while True:
            try:
                # Sample the clock ONCE per iteration.  Both secs_into and
                # secs_to_next are derived from this single snapshot so they
                # can never straddle a 5-minute boundary and produce contradictory
                # results (e.g. secs_into=299.999 → else-branch, then
                # seconds_to_next_5min()=300 → 270s prefetch_wait).
                _now = datetime.now(timezone.utc)
                secs_into = (_now.minute % 5) * 60 + _now.second + _now.microsecond / 1e6
                secs_to_next = 300.0 - secs_into

                if secs_into < self.signal_window:
                    # We're already inside the new candle's signal window
                    # (loop restarted a few seconds late after prior candle closed).
                    # Start immediately — next_market is already buffered.
                    if next_market:
                        self._log(
                            f"[CURRENT CANDLE] Trading market: {next_market.question}"
                            f" (starting {secs_into:.1f}s into candle)"
                        )
                    else:
                        self._log(f"No upcoming {self._asset_name.upper()} market found — skipping this candle")
                else:
                    # Anchor boundary target to monotonic clock so that any
                    # further Python execution time doesn't drift the sleep.
                    boundary_target = time.monotonic() + secs_to_next

                    prefetch_wait = secs_to_next - 30.0
                    if prefetch_wait > 0:
                        self._log(f"Waiting {prefetch_wait:.1f}s (pre-fetch in 30s) ...")
                        await asyncio.sleep(prefetch_wait)

                    # Log which market will be traded this candle
                    if next_market:
                        self._log(f"[CURRENT CANDLE] Trading market: {next_market.question}")
                    else:
                        self._log(f"No upcoming {self._asset_name.upper()} market found — will retry at candle open")

                    # Wait for the exact candle boundary using the pre-computed target
                    boundary_wait = boundary_target - time.monotonic()
                    if boundary_wait > 0:
                        await asyncio.sleep(boundary_wait)

                # Swap buffers: next becomes current
                current_market = next_market
                current_end_ts = next_end_ts

                # Reset state for new candle
                self._market         = current_market
                self._state          = CandleState()
                self._book_snapshot  = None
                self._pending_trade  = None
                candle_open_ts       = datetime.now(timezone.utc)
                self._log(f"-- New candle @ {candle_open_ts.strftime('%H:%M:%S')} UTC --")

                # If no market, skip this candle
                if self._market is None:
                    self._log("No active BTC market — skipping this candle")
                    # Pre-fetch next market for next loop
                    next_end_ts = current_end_ts + 300
                    next_market = get_5min_market_by_end_ts(next_end_ts, self._slug_prefix)
                    continue

                # ── Start book watcher and Chainlink simultaneously ────────
                book_stop = asyncio.Event()
                book_task = None
                if self._market:
                    book_watcher = PolymarketBookWatcher(self._market)
                    book_task = asyncio.create_task(
                        book_watcher.run_until(book_stop, on_update=self._on_book)
                    )

                chain_stop.clear()
                chain_task = asyncio.create_task(chain_stream.run_until(chain_stop))

                # ── Signal window (60s) ────────────────────────────────────
                await asyncio.sleep(self.signal_window)
                chain_stop.set()
                await chain_task

                # ── Evaluate signal ────────────────────────────────────────
                self._evaluate_and_trade()

                # ── Wait for candle to close (resolution window) ───────────
                # Run the pre-fetch concurrently with the sleep so the blocking
                # HTTP call doesn't eat into the resolution window and delay
                # the next candle start.
                remaining = seconds_to_next_5min()
                self._log(f"Signal window closed. Waiting {remaining:.0f}s for resolution ...")

                next_end_ts = current_end_ts + 300
                self._log(f"Pre-fetching market for next candle (end_ts={next_end_ts}) ...")
                _ev = asyncio.get_running_loop()
                next_market, _ = await asyncio.gather(
                    _ev.run_in_executor(None, get_5min_market_by_end_ts, next_end_ts, self._slug_prefix),
                    asyncio.sleep(remaining),
                )
                if next_market:
                    self._log(f"[NEXT CANDLE] Market pre-fetched: {next_market.question}")
                else:
                    self._log("[NEXT CANDLE] Market not found yet — will retry at next loop.")

                # ── Fire-and-forget: resolve trade + close WebSocket ───────
                # Capture references NOW so the background task owns them;
                # the main loop will reset self._pending_trade and start the
                # next candle immediately without waiting for network I/O.
                _pending       = self._pending_trade
                _book_task     = book_task
                _book_stop     = book_stop
                _feed          = self._chain_feed
                _bankroll_mode = self.bankroll_mode
                _closed_market = self._market.question if self._market else "unknown"
                _slug          = f"{self._slug_prefix}-{current_end_ts}"

                async def _close_candle(
                    _pending=_pending,
                    _slug=_slug,
                    _feed=_feed,
                    _book_task=_book_task,
                    _book_stop=_book_stop,
                    _bankroll_mode=_bankroll_mode,
                    _closed_market=_closed_market,
                ) -> None:
                    # 1. Determine resolution.
                    #    Try Polymarket first — it is the authoritative oracle for
                    #    what actually gets paid out and works for all assets.
                    #    Chainlink altcoin feeds on Polygon update on a 24-hour
                    #    heartbeat; two polls 5 minutes apart often return the same
                    #    round, making direction unreliable for non-BTC assets.
                    #    Fall back to Chainlink only if Polymarket doesn't settle
                    #    within ~14 minutes (2 min initial delay + 12 attempts × 60 s).
                    resolved_up = None
                    close_price = None
                    if _pending is not None:
                        ev = asyncio.get_running_loop()
                        # Wait 2 minutes before first poll — Polymarket markets
                        # typically propagate resolution within a few minutes of
                        # close, but polling immediately always returns None.
                        await asyncio.sleep(120)
                        for attempt in range(12):
                            try:
                                resolved_up = await ev.run_in_executor(
                                    None, get_market_resolution, _slug
                                )
                            except Exception as exc:
                                self._log(f"Polymarket resolution poll error: {exc}")
                            if resolved_up is not None:
                                self._log(
                                    f"Polymarket resolution: {'UP' if resolved_up else 'DOWN'}"
                                    f" (attempt {attempt + 1})"
                                )
                                break
                            await asyncio.sleep(60)
                        else:
                            # Polymarket didn't settle in time — fall back to Chainlink
                            self._log(
                                "Polymarket resolution timed out — falling back to Chainlink"
                            )
                            try:
                                close_pt = await ev.run_in_executor(None, _feed.latest)
                                close_price = close_pt.price
                            except Exception as exc:
                                self._log(f"Chainlink close price error: {exc}")
                        self._resolve_and_log_trade(_pending, close_price, resolved_up)
                        self._update_bankroll(_pending)
                    elif _bankroll_mode == "live_balance" and self.trader:
                        try:
                            self.bankroll = self.trader.get_usdc_balance()
                            self._log(f"Bankroll (live): ${self.bankroll:.2f} USDC")
                        except Exception as exc:
                            self._log(f"Balance read failed: {exc} -- keeping ${self.bankroll:.2f}")
                    # 2. Stop the WebSocket for this candle
                    if _book_task:
                        _book_stop.set()
                        try:
                            await _book_task
                        except Exception:
                            pass
                    self._log(f"[{_closed_market}] Candle resolved.\n")

                asyncio.create_task(_close_candle())

            except Exception as e:
                self._log(f"[ERROR] Exception in main loop: {e}")
                import traceback
                self._log(traceback.format_exc())
                await asyncio.sleep(10)  # Prevent tight error loop

    # ── Trade outcome & logging ────────────────────────────────────────

    def _resolve_and_log_trade(
        self,
        record: TradeRecord,
        close_price: float | None,
        resolved_up: bool | None = None,
    ) -> None:
        """Fill in candle close price and win/loss, then write to CSV.

        resolved_up, if provided, is used directly (Polymarket oracle result).
        close_price is used as a fallback to compute direction when resolved_up
        is None (Chainlink path — reliable for BTC, unreliable for altcoins).
        """
        if record is None:
            return
        if resolved_up is None and close_price is not None:
            resolved_up = close_price > record.candle_open_price
        if resolved_up is not None:
            won = (record.direction == "UP" and resolved_up) or \
                  (record.direction == "DOWN" and not resolved_up)
            record.candle_close_price = round(close_price, 2) if close_price is not None else None
            record.resolved_up        = resolved_up
            record.won                = won
            result = "WIN" if won else "LOSS"
            price_str = (
                f"open=${record.candle_open_price:,.5f} close=${close_price:,.5f}"
                if close_price is not None
                else f"open=${record.candle_open_price:,.5f} (Polymarket resolution)"
            )
            self._log(
                f"Trade result: {result} | {price_str} | "
                f"net_contracts={record.net_contracts:.4f}"
            )
        else:
            self._log("Could not determine trade result (Polymarket and Chainlink both unavailable)")
        self._write_trade_csv(record)

    def _update_bankroll(self, record: TradeRecord | None) -> None:
        """
        Adjust bankroll after a resolved trade, depending on bankroll_mode.

        "fixed"        — never changes
        "compounding"  — add net win or subtract bet loss
        "live_balance" — read fresh balance from Polymarket (handled in main loop)
        """
        if record is None or record.won is None:
            return
        if self.bankroll_mode == "fixed":
            return
        if self.bankroll_mode == "compounding":
            if record.won:
                # Net profit = net_contracts * $1 payout - bet already spent
                net_profit = record.net_contracts - record.bet_usdc
                self.bankroll += net_profit
            else:
                self.bankroll -= record.bet_usdc
                self.bankroll = max(self.bankroll, 0.0)
            self._log(f"Bankroll updated (compounding): ${self.bankroll:.2f} USDC")
        # "live_balance" update is handled in the main loop after each candle

    def _write_trade_csv(self, record: TradeRecord) -> None:
        """Append a TradeRecord row to logs/trades.csv."""
        self._trade_log_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self._trade_log_path.exists()
        row = asdict(record)
        with open(self._trade_log_path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row.keys()))
            if is_new:
                writer.writeheader()
            writer.writerow(row)
        self._log(f"Trade logged -> {self._trade_log_path}")

    # ── Logging ───────────────────────────────────────────────────────

    def _log(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        print(f"[{ts}] {msg}")


def run_live(config_path: str = "config.yaml", signals_path: str = "results/momentum_analysis.json") -> None:
    cfg     = load_config(config_path)
    signals = load_signals(signals_path)
    trader  = LiveTrader(cfg, signals)
    asyncio.run(trader.run())
