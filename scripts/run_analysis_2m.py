"""
2-Minute Signal Window Analysis
================================
Same methodology as run_analysis.py but measures momentum across the first
TWO minutes of each 5-minute candle instead of just the first minute.

Results are written to results/{asset}_2m/ so nothing in results/{asset}/
(the live-trader signal file) is touched.

Usage:
    python scripts/run_analysis_2m.py
    python scripts/run_analysis_2m.py --config configs/btc_2m.yaml
    python scripts/run_analysis_2m.py --days 180 --refresh
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd
import yaml
from src.data.binance_fetcher import fetch_historical, build_session_dataset_2m
from src.analysis.momentum_analysis import (
    analyze_thresholds,
    analyze_net_direction,
    find_best_signals,
    print_results,
    save_results,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC 5-min momentum analysis — 2-minute signal window")
    parser.add_argument("--config",  default="configs/btc_2m.yaml", help="Path to config file")
    parser.add_argument("--days",    type=int, default=None,         help="Override historical_days")
    parser.add_argument("--refresh", action="store_true",            help="Force re-download of data")
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    days        = args.days or cfg["data"]["historical_days"]
    thresholds  = cfg["analysis"]["thresholds"]
    min_samples = cfg["analysis"]["min_samples"]
    asset_name  = cfg.get("asset", {}).get("name", "btc")
    results_dir = f"results/{asset_name}_2m"
    Path(results_dir).mkdir(parents=True, exist_ok=True)

    print(f"\n{'='*60}")
    print(f"  {asset_name.upper()} 5-Minute Momentum Analysis — 2-Minute Window")
    print(f"  Days: {days}   Thresholds: {thresholds}")
    print(f"{'='*60}")

    # ── 1. Fetch data (reuses the same cache as run_analysis.py) ───────
    df_5m, df_1m = fetch_historical(
        symbol        = cfg["data"]["symbol"],
        days          = days,
        cache_dir     = f"data/{asset_name}",
        force_refresh = args.refresh,
    )

    # ── 2. Build 2-minute session features ─────────────────────────────
    sessions_2m = build_session_dataset_2m(df_5m, df_1m)
    print(f"\nSessions built: {len(sessions_2m):,}")
    print(f"  Up sessions  : {sessions_2m['session_up'].sum():,} ({sessions_2m['session_up'].mean():.1%})")
    print(f"  Down sessions: {(~sessions_2m['session_up']).sum():,} ({(~sessions_2m['session_up']).mean():.1%})")

    # Rename 2m columns to the names analyze_thresholds / analyze_net_direction
    # expect — the math is identical, only the measurement window differs.
    sessions = sessions_2m.rename(columns={
        "move_up_2m":   "move_up_1m",
        "move_down_2m": "move_down_1m",
        "net_move_2m":  "net_move_1m",
    })

    # ── 3. Spike analysis ───────────────────────────────────────────────
    print("\n[Analysis 1] Spike signal (max up/down move in first 2 minutes)")
    spike_results = analyze_thresholds(sessions, thresholds, min_samples)
    print_results(spike_results, "Spike Signal (2m) — Accuracy by Threshold")
    save_results(spike_results, f"{results_dir}/spike_analysis_2m")

    # ── 4. Net move analysis ────────────────────────────────────────────
    print("\n[Analysis 2] Net move signal (2-minute close vs open)")
    net_results = analyze_net_direction(sessions, thresholds, min_samples)
    print_results(net_results, "Net Move Signal (2m) — Accuracy by Threshold")
    save_results(net_results, f"{results_dir}/net_analysis_2m")

    # ── 5. Best signals ─────────────────────────────────────────────────
    combined = spike_results.copy()
    combined["signal"] = "spike"
    net_copy = net_results.copy()
    if "signal" not in net_copy.columns:
        net_copy["signal"] = "net_move"
    all_results = pd.concat([combined, net_copy], ignore_index=True)

    best = find_best_signals(all_results, min_accuracy=0.55)
    print_results(best, "Best Signals — 2m Window (accuracy >= 55%, CI low >= 50%)")
    save_results(best, f"{results_dir}/momentum_analysis")

    print(f"\nDone. Results in {results_dir}/")
    print(f"Top signal: {best.iloc[0].to_dict() if not best.empty else 'none found'}")


if __name__ == "__main__":
    main()
