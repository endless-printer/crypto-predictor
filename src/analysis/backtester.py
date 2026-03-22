"""
Strategy Backtester
====================
Simulates trading on historical data using the momentum signals discovered
in momentum_analysis.py.

For each 5-min session in the test set:
  1. Check if the first-minute price move exceeds the threshold.
  2. If so, determine the predicted direction (UP → buy Yes, DOWN → buy No).
  3. Calculate the Kelly fraction based on the signal's historical accuracy
     and the current Yes/No market price.
  4. Size the bet (capped at max_kelly_fraction of bankroll).
  5. Resolve at candle close.
  6. Track bankroll, P&L, win rate, Sharpe, max drawdown.

Kelly Criterion
---------------
For a binary bet that pays $1 on a $p contract (costs p, wins 1-p net):
  b = net odds = (1 - price) / price   (e.g. 60¢ → b = 40/60 = 0.667)
  p = estimated win probability (from our accuracy analysis)
  Kelly fraction f* = (b*p - (1-p)) / b = p - (1-p)/b
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd


# ── Kelly ─────────────────────────────────────────────────────────────────────

def kelly_fraction(win_prob: float, price_cents: float) -> float:
    """
    Full Kelly fraction for a binary prediction-market contract.

    Parameters
    ----------
    win_prob    : estimated probability of winning (0–1)
    price_cents : cost of the contract in cents (0–100)

    Returns
    -------
    Fraction of bankroll to bet (can be negative → don't bet)
    """
    if price_cents <= 0 or price_cents >= 100:
        return 0.0
    p = win_prob
    price = price_cents / 100.0        # normalize to [0, 1]
    b = (1 - price) / price            # net odds (profit per $ risked)
    f = (b * p - (1 - p)) / b
    return max(0.0, f)


# ── Trade record ──────────────────────────────────────────────────────────────

@dataclass
class Trade:
    timestamp:      pd.Timestamp
    direction:      Literal["UP", "DOWN"]
    threshold:      float
    signal_type:    str                # "spike" or "net"
    accuracy:       float              # estimated win prob
    price_cents:    float              # cost of contract bought
    kelly_f:        float              # raw Kelly fraction
    bet_fraction:   float              # capped fraction actually used
    bet_dollars:    float              # dollar amount wagered
    bankroll_before: float
    won:            bool
    pnl:            float
    fee:            float
    bankroll_after: float


# ── Backtester ────────────────────────────────────────────────────────────────

@dataclass
class BacktestConfig:
    # Signal configuration
    threshold:          float = 50.0
    direction:          Literal["UP", "DOWN", "BOTH"] = "BOTH"
    signal_type:        str   = "spike"      # "spike" or "net"
    estimated_accuracy: float = 0.60        # from analysis phase

    # Market pricing
    yes_price_cents:    float = 60.0        # simulated Yes ask
    no_price_cents:     float = 40.0        # simulated No ask (= 100 - yes)

    # Money management
    initial_bankroll:   float = 1_000.0
    max_kelly_fraction: float = 0.25        # full Kelly is aggressive; cap it
    half_kelly:         bool  = True        # use half-Kelly (common risk mgmt)
    fee_rate:           float = 0.07        # 7% Kalshi fee on winnings

    # Test/train split (applied to the sessions DataFrame passed in)
    use_test_set:       bool  = True        # if False, use full dataset


class Backtester:
    def __init__(self, config: BacktestConfig):
        self.cfg = config
        self.trades: list[Trade] = []
        self.bankroll = config.initial_bankroll

    # ── Signal detection ───────────────────────────────────────────────

    def _signal(self, row: pd.Series) -> Literal["UP", "DOWN", None]:
        cfg = self.cfg
        if cfg.signal_type == "spike":
            if cfg.direction in ("UP", "BOTH") and row["move_up_1m"] >= cfg.threshold:
                return "UP"
            if cfg.direction in ("DOWN", "BOTH") and row["move_down_1m"] >= cfg.threshold:
                return "DOWN"
        else:  # net
            if cfg.direction in ("UP", "BOTH") and row["net_move_1m"] >= cfg.threshold:
                return "UP"
            if cfg.direction in ("DOWN", "BOTH") and row["net_move_1m"] <= -cfg.threshold:
                return "DOWN"
        return None

    # ── Run ────────────────────────────────────────────────────────────

    def run(self, sessions: pd.DataFrame) -> "BacktestResult":
        self.trades = []
        self.bankroll = self.cfg.initial_bankroll
        cfg = self.cfg

        for ts, row in sessions.iterrows():
            direction = self._signal(row)
            if direction is None:
                continue

            # Contract price & estimated win prob
            if direction == "UP":
                price_c = cfg.yes_price_cents
            else:
                price_c = cfg.no_price_cents

            acc = cfg.estimated_accuracy
            kf  = kelly_fraction(acc, price_c)
            if cfg.half_kelly:
                kf /= 2.0
            bet_f  = min(kf, cfg.max_kelly_fraction)
            bet_dollars = self.bankroll * bet_f

            if bet_dollars < 0.01:
                continue   # no edge / bankroll depleted

            # Outcome
            session_went_up = bool(row["session_up"])
            won = (direction == "UP" and session_went_up) or \
                  (direction == "DOWN" and not session_went_up)

            price_frac = price_c / 100.0
            if won:
                gross_profit = bet_dollars * (1 - price_frac) / price_frac
                fee = gross_profit * cfg.fee_rate
                pnl = gross_profit - fee
            else:
                pnl = -bet_dollars
                fee = 0.0

            bankroll_after = self.bankroll + pnl

            trade = Trade(
                timestamp=ts,
                direction=direction,
                threshold=cfg.threshold,
                signal_type=cfg.signal_type,
                accuracy=acc,
                price_cents=price_c,
                kelly_f=kf * (2 if cfg.half_kelly else 1),
                bet_fraction=bet_f,
                bet_dollars=bet_dollars,
                bankroll_before=self.bankroll,
                won=won,
                pnl=pnl,
                fee=fee,
                bankroll_after=bankroll_after,
            )
            self.trades.append(trade)
            self.bankroll = bankroll_after

        return BacktestResult(self.trades, cfg.initial_bankroll)


# ── Results ───────────────────────────────────────────────────────────────────

class BacktestResult:
    def __init__(self, trades: list[Trade], initial_bankroll: float):
        self.trades = trades
        self.initial_bankroll = initial_bankroll
        self.df = pd.DataFrame([asdict(t) for t in trades]) if trades else pd.DataFrame()

    # ── Metrics ────────────────────────────────────────────────────────

    @property
    def n_trades(self) -> int:
        return len(self.trades)

    @property
    def final_bankroll(self) -> float:
        if not self.trades:
            return self.initial_bankroll
        return self.trades[-1].bankroll_after

    @property
    def total_pnl(self) -> float:
        return self.final_bankroll - self.initial_bankroll

    @property
    def roi(self) -> float:
        return self.total_pnl / self.initial_bankroll

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        return sum(t.won for t in self.trades) / len(self.trades)

    @property
    def max_drawdown(self) -> float:
        if not self.df.empty:
            equity = self.df["bankroll_after"]
            rolling_max = equity.cummax()
            dd = (equity - rolling_max) / rolling_max
            return float(dd.min())
        return 0.0

    @property
    def sharpe(self) -> float:
        if self.df.empty or len(self.df) < 5:
            return 0.0
        returns = self.df["pnl"] / self.df["bankroll_before"]
        std = returns.std()
        if std == 0 or np.isnan(std):
            return 0.0
        raw = float(returns.mean() / std * np.sqrt(252 * 288))
        # Cap at a sane ceiling to prevent overflow from small samples
        return min(raw, 999.0)

    def summary(self) -> dict:
        return {
            "n_trades":        self.n_trades,
            "win_rate":        round(self.win_rate, 4),
            "initial_bankroll": self.initial_bankroll,
            "final_bankroll":  round(self.final_bankroll, 2),
            "total_pnl":       round(self.total_pnl, 2),
            "roi_pct":         round(self.roi * 100, 2),
            "max_drawdown_pct": round(self.max_drawdown * 100, 2),
            "sharpe":          round(self.sharpe, 3),
        }

    def print_summary(self) -> None:
        s = self.summary()
        print(f"\n{'-'*50}")
        print(f"  Backtest Results")
        print(f"{'-'*50}")
        for k, v in s.items():
            print(f"  {k:<22} {v}")
        print(f"{'-'*50}")

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.df.to_csv(path.with_suffix(".csv"), index=False)
        with open(path.with_suffix(".json"), "w") as f:
            json.dump(self.summary(), f, indent=2)
        print(f"  Saved backtest -> {path.with_suffix('.csv')}")


# ── Multi-config sweep ─────────────────────────────────────────────────────────

def sweep_configs(
    sessions: pd.DataFrame,
    analysis_results: pd.DataFrame,
    initial_bankroll: float = 1_000.0,
    max_kelly: float = 0.25,
    fee_rate: float = 0.07,
    yes_price: float = 60.0,
) -> pd.DataFrame:
    """
    Run a backtest for every (threshold, direction) found in analysis_results
    and return a summary DataFrame sorted by ROI.
    """
    rows = []
    no_price = 100 - yes_price

    for _, sig in analysis_results.iterrows():
        direction = sig["direction"]
        price_c   = yes_price if direction == "UP" else no_price

        cfg = BacktestConfig(
            threshold=sig["threshold"],
            direction=direction,
            signal_type=sig.get("signal", "spike"),
            estimated_accuracy=sig["accuracy"],
            yes_price_cents=yes_price,
            no_price_cents=no_price,
            initial_bankroll=initial_bankroll,
            max_kelly_fraction=max_kelly,
            half_kelly=True,
            fee_rate=fee_rate,
        )
        bt = Backtester(cfg)
        result = bt.run(sessions)
        s = result.summary()
        s["threshold"] = sig["threshold"]
        s["direction"] = direction
        s["est_accuracy"] = sig["accuracy"]
        rows.append(s)

    df = pd.DataFrame(rows)
    if not df.empty:
        # Sort: penalise signals with fewer than 30 test trades (unreliable Sharpe)
        df["_sort_key"] = df.apply(
            lambda r: r["sharpe"] if r["n_trades"] >= 30 else r["sharpe"] * 0.1, axis=1
        )
        df.sort_values("_sort_key", ascending=False, inplace=True)
        df.drop(columns=["_sort_key"], inplace=True)
        df.reset_index(drop=True, inplace=True)
    return df
