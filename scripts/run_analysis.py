"""
Step 1 — Historical Momentum Analysis
======================================
Fetches 90 days of 5-min and 1-min BTC data from Binance,
builds per-session features, then runs the first-minute
momentum analysis at every dollar threshold defined in config.yaml.

Results are saved to results/momentum_analysis.{csv,json}.

Usage:
    python scripts/run_analysis.py
    python scripts/run_analysis.py --days 180 --refresh
"""

import argparse
import sys
from pathlib import Path

# Make src importable when running from the project root
sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml
from src.data.binance_fetcher import fetch_historical, build_session_dataset
from src.analysis.momentum_analysis import (
    analyze_thresholds,
    analyze_net_direction,
    find_best_signals,
    print_results,
    save_results,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC 5-min momentum analysis")
    parser.add_argument("--config",  default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--days",    type=int, default=None,  help="Override historical_days")
    parser.add_argument("--refresh", action="store_true",     help="Force re-download of data")
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    days        = args.days or cfg["data"]["historical_days"]
    thresholds  = cfg["analysis"]["thresholds"]
    min_samples = cfg["analysis"]["min_samples"]
    asset_name  = cfg.get("asset", {}).get("name", "btc")
    results_dir = f"results/{asset_name}"
    Path(results_dir).mkdir(parents=True, exist_ok=True)

    print(f"\n{'='*60}")
    print(f"  {asset_name.upper()} 5-Minute Momentum Analysis")
    print(f"  Days: {days}   Thresholds: {thresholds}")
    print(f"{'='*60}")

    # ── 1. Fetch data ──────────────────────────────────────────────────
    df_5m, df_1m = fetch_historical(
        symbol        = cfg["data"]["symbol"],
        days          = days,
        cache_dir     = f"data/{asset_name}",
        force_refresh = args.refresh,
    )

    # ── 2. Build session features ──────────────────────────────────────
    sessions = build_session_dataset(df_5m, df_1m)
    print(f"\nSessions built: {len(sessions):,}")
    print(f"  Up sessions  : {sessions['session_up'].sum():,} ({sessions['session_up'].mean():.1%})")
    print(f"  Down sessions: {(~sessions['session_up']).sum():,} ({(~sessions['session_up']).mean():.1%})")

    # ── 3. Spike analysis (high/low of first minute) ───────────────────
    print("\n[Analysis 1] Spike signal (max up/down move in first minute)")
    spike_results = analyze_thresholds(sessions, thresholds, min_samples)
    print_results(spike_results, "Spike Signal — Accuracy by Threshold")
    save_results(spike_results, f"{results_dir}/spike_analysis")

    # ── 4. Net move analysis (close of first minute vs open) ───────────
    print("\n[Analysis 2] Net move signal (first-minute close vs open)")
    net_results = analyze_net_direction(sessions, thresholds, min_samples)
    print_results(net_results, "Net Move Signal — Accuracy by Threshold")
    save_results(net_results, f"{results_dir}/net_analysis")

    # ── 5. Best signals (used by live trader) ─────────────────────────
    combined = spike_results.copy()
    combined["signal"] = "spike"
    net_copy = net_results.copy()
    if "signal" not in net_copy.columns:
        net_copy["signal"] = "net_move"
    import pandas as pd
    all_results = pd.concat([combined, net_copy], ignore_index=True)

    best = find_best_signals(all_results, min_accuracy=0.55)
    print_results(best, "Best Signals (accuracy >= 55%, CI low >= 50%)")
    save_results(best, f"{results_dir}/momentum_analysis")   # live trader reads this

    print(f"\nDone. Top signal: {best.iloc[0].to_dict() if not best.empty else 'none found'}")


if __name__ == "__main__":
    main()
