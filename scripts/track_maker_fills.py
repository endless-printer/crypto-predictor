#!/usr/bin/env python3
"""
track_maker_fills.py — Polymarket maker order fill rate tracker.

For every live (non-dry-run) trade in logs/trades_*.csv that has an order_id,
queries the Polymarket CLOB API to determine fill status and computes:

  • Fill rate by asset and overall
  • Maker rebate earned on filled orders
  • Opportunity cost of unfilled orders (correct signal, order never hit)
  • Lucky misses (wrong signal, order never hit — a hidden benefit of maker orders)
  • Net maker drag/benefit vs. switching to taker
  • 7-day rolling trend in fill rate

Appends a daily snapshot to results/fill_rate_history.csv so you can track
the trend over time. Designed to run via GitHub Actions every 3 days.

Usage:
    python scripts/track_maker_fills.py [--days 30]

Environment variables:
    POLY_WALLET_ADDRESS   — Your 0x wallet address (read-only, no key needed)
    MAKER_REBATE_RATE     — Decimal rebate rate per filled notional (default: 0.0)
                            Set to whatever Polymarket advertises at the time.

GitHub Actions: see .github/workflows/track_fills.yml
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

# ── Config ─────────────────────────────────────────────────────────────────────

CLOB_BASE = "https://clob.polymarket.com"

# Polymarket currently pays 0% maker rebate on standard accounts.
# Update this if/when they introduce a rebate programme.
MAKER_REBATE_RATE = float(os.environ.get("MAKER_REBATE_RATE", "0.0"))

LOG_DIR     = Path("logs")
RESULTS_DIR = Path("results")
HISTORY_FILE = RESULTS_DIR / "fill_rate_history.csv"

# CLOB order status strings
_FILLED    = {"MATCHED", "matched"}
_PARTIAL   = {"PARTIALLY_MATCHED", "partially_matched"}
_CANCELLED = {"CANCELLED", "cancelled", "EXPIRED", "expired"}
_OPEN      = {"OPEN", "open"}


# ── CLOB helpers ───────────────────────────────────────────────────────────────

def _get(url: str, params: dict | None = None, timeout: int = 15) -> dict:
    r = requests.get(url, params=params or {}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_order_status(order_id: str) -> dict | None:
    """
    Fetch one order from the CLOB.  Returns a normalised dict:
        status         : "filled" | "partial" | "cancelled" | "open"
        fill_fraction  : 0.0 – 1.0
        size_matched   : float  (USDC notional filled)
        price          : float  (limit price as fraction, e.g. 0.63)
    Returns None if the order_id is unknown.
    """
    try:
        data = _get(f"{CLOB_BASE}/orders/{order_id}")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise

    status_raw    = data.get("status", "")
    size_orig     = float(data.get("original_size", data.get("size", 0)) or 0)
    size_matched  = float(data.get("size_matched", 0) or 0)
    price         = float(data.get("price", 0.5) or 0.5)

    if status_raw in _FILLED or (size_orig > 0 and size_matched >= size_orig * 0.99):
        status = "filled"
        fill_fraction = 1.0
    elif status_raw in _PARTIAL or size_matched > 0:
        status = "partial"
        fill_fraction = size_matched / size_orig if size_orig else 0.0
    elif status_raw in _CANCELLED:
        status = "cancelled"
        fill_fraction = 0.0
    else:
        status = "open"
        fill_fraction = 0.0

    return {
        "status":        status,
        "fill_fraction": fill_fraction,
        "size_matched":  size_matched,
        "price":         price,
    }


# ── Trade log loading ──────────────────────────────────────────────────────────

def load_live_trades(days_back: int) -> pd.DataFrame:
    """
    Load all non-dry-run trades from logs/trades_*.csv that have an order_id
    and fall within the last `days_back` days.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
    frames = []
    for csv_path in sorted(LOG_DIR.glob("trades_*.csv")):
        asset = csv_path.stem.replace("trades_", "")
        try:
            df = pd.read_csv(csv_path, parse_dates=["timestamp"])
        except Exception as exc:
            print(f"[WARN] Could not read {csv_path}: {exc}", file=sys.stderr)
            continue
        if df.empty:
            continue

        # Normalise timestamp timezone
        if df["timestamp"].dt.tz is None:
            df["timestamp"] = df["timestamp"].dt.tz_localize("UTC")
        else:
            df["timestamp"] = df["timestamp"].dt.tz_convert("UTC")

        df["asset"] = asset

        # Filter: live trades only, with an order_id, within the window
        has_order_id = "order_id" in df.columns
        is_live      = df["dry_run"].astype(str).str.lower().isin(["false", "0"])
        in_window    = df["timestamp"] >= cutoff

        mask = is_live & in_window
        if has_order_id:
            mask &= df["order_id"].notna() & (df["order_id"].astype(str).str.len() > 2)

        df = df[mask].copy()
        if not df.empty:
            frames.append(df)

    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


# ── Core analysis ──────────────────────────────────────────────────────────────

def analyse_fills(trades: pd.DataFrame) -> pd.DataFrame:
    """
    For each trade row, fetch CLOB order status and compute fill metrics.
    Returns an enriched DataFrame with extra columns:
        fill_status, fill_fraction, size_matched,
        rebate_earned, opportunity_cost, lucky_miss
    """
    if trades.empty:
        return trades

    print(f"Querying CLOB for {len(trades)} live orders …")
    results = []
    for _, row in trades.iterrows():
        order_id = str(row.get("order_id", ""))
        status_info = fetch_order_status(order_id)

        if status_info is None:
            fill_status   = "not_found"
            fill_fraction = 0.0
            size_matched  = 0.0
        else:
            fill_status   = status_info["status"]
            fill_fraction = status_info["fill_fraction"]
            size_matched  = status_info["size_matched"]

        # Rebate earned on the filled portion
        # notional = contracts matched × price; rebate = notional × rebate_rate
        price_frac    = float(row.get("price_cents", 50)) / 100.0
        rebate_earned = size_matched * price_frac * MAKER_REBATE_RATE

        # Opportunity cost — only for unresolved/cancelled orders
        won            = row.get("won")
        net_contracts  = float(row.get("net_contracts", 0) or 0)
        bet_usdc       = float(row.get("bet_usdc", 0) or 0)
        expected_profit = max(0.0, net_contracts - bet_usdc)

        unfilled = fill_status in ("cancelled", "open", "not_found")

        # Missed a win: had the right signal, order didn't fill
        opportunity_cost = expected_profit if (unfilled and won is True)  else 0.0
        # Avoided a loss: had the wrong signal, order didn't fill
        lucky_miss       = bet_usdc        if (unfilled and won is False) else 0.0

        results.append({
            **row.to_dict(),
            "fill_status":      fill_status,
            "fill_fraction":    fill_fraction,
            "size_matched":     size_matched,
            "rebate_earned":    rebate_earned,
            "opportunity_cost": opportunity_cost,
            "lucky_miss":       lucky_miss,
        })

    return pd.DataFrame(results)


def asset_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate fill metrics per asset."""
    rows = []
    for asset, grp in df.groupby("asset"):
        n_total     = len(grp)
        n_filled    = (grp["fill_status"] == "filled").sum()
        n_partial   = (grp["fill_status"] == "partial").sum()
        n_cancelled = (grp["fill_status"].isin(["cancelled", "not_found"])).sum()
        n_open      = (grp["fill_status"] == "open").sum()
        fill_rate   = (n_filled + n_partial) / n_total if n_total else 0.0

        rebate_total     = grp["rebate_earned"].sum()
        opp_cost_total   = grp["opportunity_cost"].sum()
        lucky_miss_total = grp["lucky_miss"].sum()
        # Net maker effect: rebates + avoided losses − missed wins
        net_maker_effect = rebate_total + lucky_miss_total - opp_cost_total

        rows.append({
            "asset":             asset,
            "orders":            n_total,
            "filled":            n_filled,
            "partial":           n_partial,
            "cancelled_open":    n_cancelled + n_open,
            "fill_rate":         fill_rate,
            "rebate_earned":     rebate_total,
            "opportunity_cost":  opp_cost_total,
            "lucky_miss":        lucky_miss_total,
            "net_maker_effect":  net_maker_effect,
        })
    return pd.DataFrame(rows).sort_values("asset")


# ── History tracking ───────────────────────────────────────────────────────────

def append_history(summary: pd.DataFrame, days_back: int) -> pd.DataFrame:
    """
    Append today's aggregate fill rate to results/fill_rate_history.csv.
    Returns the full history for trend display.
    """
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()

    # Build today's row (one row per asset)
    new_rows = summary[["asset", "orders", "fill_rate", "net_maker_effect"]].copy()
    new_rows.insert(0, "date", today)
    new_rows.insert(1, "days_window", days_back)

    if HISTORY_FILE.exists():
        history = pd.read_csv(HISTORY_FILE)
        # Drop any existing entry for today (idempotent re-runs)
        history = history[~((history["date"] == today))]
        history = pd.concat([history, new_rows], ignore_index=True)
    else:
        history = new_rows

    history.to_csv(HISTORY_FILE, index=False)
    return history


def compute_trend(history: pd.DataFrame) -> pd.DataFrame:
    """
    For each asset, compute fill rate trend: last 2 periods vs. the 2 before.
    Returns a DataFrame with a 'trend' column: ↑ / ↓ / →
    """
    rows = []
    for asset, grp in history.groupby("asset"):
        grp = grp.sort_values("date")
        if len(grp) < 2:
            trend = "→ (need more history)"
        else:
            recent = grp["fill_rate"].iloc[-2:].mean()
            prior  = grp["fill_rate"].iloc[:-2].mean() if len(grp) > 2 else recent
            delta  = recent - prior
            trend  = "↑ improving" if delta > 0.03 else ("↓ declining" if delta < -0.03 else "→ stable")
        rows.append({"asset": asset, "fill_rate_trend": trend})
    return pd.DataFrame(rows)


# ── Reporting ─────────────────────────────────────────────────────────────────

def print_report(summary: pd.DataFrame, history: pd.DataFrame) -> None:
    try:
        from tabulate import tabulate
        _tabulate = lambda df, **kw: tabulate(df, **kw, showindex=False)
    except ImportError:
        _tabulate = lambda df, **kw: df.to_string(index=False)

    trend_df = compute_trend(history)
    report   = summary.merge(trend_df, on="asset", how="left")

    sep = "=" * 68
    print(f"\n{sep}")
    print("  POLYMARKET MAKER FILL RATE REPORT")
    print(f"  Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    print(sep)

    # ── Fill rate table ───────────────────────────────────────────────────────
    fill_tbl = report[[
        "asset", "orders", "filled", "partial", "cancelled_open",
        "fill_rate", "fill_rate_trend",
    ]].copy()
    fill_tbl["fill_rate"] = fill_tbl["fill_rate"].map(lambda x: f"{x:.1%}")
    print("\n── Fill Rates ──────────────────────────────────────────────────────")
    print(_tabulate(fill_tbl, headers="keys", tablefmt="simple"))

    # ── Economics table ───────────────────────────────────────────────────────
    econ_tbl = report[[
        "asset", "rebate_earned", "opportunity_cost", "lucky_miss", "net_maker_effect",
    ]].copy()
    for col in ["rebate_earned", "opportunity_cost", "lucky_miss", "net_maker_effect"]:
        econ_tbl[col] = econ_tbl[col].map(lambda x: f"${x:.2f}")
    print("\n── Maker Order Economics ───────────────────────────────────────────")
    print("  rebate_earned   = maker rebates received on filled orders")
    print("  opportunity_cost= missed profits (correct signal, order didn't fill)")
    print("  lucky_miss      = losses avoided (wrong signal, order didn't fill)")
    print("  net_maker_effect= rebates + lucky_misses − opportunity_cost")
    print("  Positive net_maker_effect → maker orders are helping you.")
    print("  Negative net_maker_effect → consider switching to taker orders.")
    print()
    print(_tabulate(econ_tbl, headers="keys", tablefmt="simple"))

    # ── Aggregate row ─────────────────────────────────────────────────────────
    total_orders = report["orders"].sum()
    total_fill   = (report["filled"] + report["partial"]).sum()
    overall_rate = total_fill / total_orders if total_orders else 0.0
    net_total    = report["net_maker_effect"].apply(
        lambda x: float(str(x).replace("$", ""))
    ).sum() if isinstance(report["net_maker_effect"].iloc[0], str) else report["net_maker_effect"].sum()

    print(f"\n── Portfolio Total ─────────────────────────────────────────────────")
    print(f"  Total live orders : {total_orders}")
    print(f"  Overall fill rate : {overall_rate:.1%}")
    print(f"  Net maker effect  : ${report['net_maker_effect'].apply(lambda x: float(str(x).replace('$',''))).sum():.2f}")

    # ── History (last 6 snapshots) ────────────────────────────────────────────
    if len(history) > 1:
        print("\n── Fill Rate History (last 6 snapshots per asset) ──────────────────")
        recent = (
            history.sort_values("date")
            .groupby("asset")
            .tail(6)[["date", "asset", "fill_rate", "net_maker_effect"]]
        )
        recent["fill_rate"]       = recent["fill_rate"].map(lambda x: f"{x:.1%}")
        recent["net_maker_effect"] = recent["net_maker_effect"].map(lambda x: f"${x:.2f}")
        print(_tabulate(recent, headers="keys", tablefmt="simple"))

    print(f"\n  History saved to: {HISTORY_FILE}")
    print(sep + "\n")


# ── GitHub Actions step summary ───────────────────────────────────────────────

def write_gha_summary(summary: pd.DataFrame) -> None:
    """Write a markdown summary to $GITHUB_STEP_SUMMARY if running in Actions."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    lines = ["# Polymarket Maker Fill Rate\n"]
    lines.append(f"**Run:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n")
    lines.append("| Asset | Orders | Fill Rate | Net Maker Effect |")
    lines.append("|-------|--------|-----------|-----------------|")
    for _, row in summary.iterrows():
        lines.append(
            f"| {row['asset'].upper()} | {int(row['orders'])} "
            f"| {row['fill_rate']:.1%} | ${row['net_maker_effect']:.2f} |"
        )

    with open(summary_path, "a") as f:
        f.write("\n".join(lines) + "\n")


# ── Entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Track Polymarket maker fill rates.")
    parser.add_argument("--days", type=int, default=int(os.environ.get("DAYS_BACK", "30")),
                        help="How many days of trade history to analyse (default: 30)")
    args = parser.parse_args()

    trades = load_live_trades(args.days)

    if trades.empty:
        print(
            f"\nNo live trades with order_ids found in logs/ for the last {args.days} days.\n"
            "This script only analyses real (non-dry-run) orders. Run it once you go live.\n"
            "Tip: make sure live_trader.py is storing order_id in the CSV (TradeRecord.order_id).\n"
        )
        sys.exit(0)

    enriched = analyse_fills(trades)
    summary  = asset_summary(enriched)
    history  = append_history(summary, args.days)
    print_report(summary, history)
    write_gha_summary(summary)


if __name__ == "__main__":
    main()
