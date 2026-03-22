"""
Step 2 — Backtest the Strategy on Historical Data
===================================================
Loads the signals from run_analysis.py, then runs a walk-forward
backtest on the out-of-sample (held-out) portion of the session data.

Outputs:
  - Console summary table (one row per signal)
  - results/backtest_summary.{csv,json}
  - results/backtest_trades_<threshold>_<direction>.csv  (per-trade log)

Usage:
    python scripts/run_backtest.py
    python scripts/run_backtest.py --yes-price 55 --bankroll 500
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd
import yaml

from src.data.binance_fetcher import fetch_historical, build_session_dataset
from src.analysis.momentum_analysis import (
    analyze_thresholds,
    analyze_net_direction,
    find_best_signals,
    print_results,
)
from src.analysis.backtester import (
    BacktestConfig,
    Backtester,
    sweep_configs,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC strategy backtester")
    parser.add_argument("--config",    default="config.yaml")
    parser.add_argument("--yes-price", type=float, default=None,
                        help="Simulated Yes ask price in cents (default from config)")
    parser.add_argument("--bankroll",  type=float, default=None)
    parser.add_argument("--max-kelly", type=float, default=None)
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    bt_cfg    = cfg["backtest"]
    yes_price = args.yes_price or bt_cfg["assumed_yes_price"]
    bankroll  = args.bankroll  or bt_cfg["initial_bankroll"]
    max_kelly = args.max_kelly or bt_cfg["max_kelly_fraction"]
    fee_rate  = bt_cfg["fee_rate"]
    test_split = bt_cfg["test_split"]

    asset_name  = cfg.get("asset", {}).get("name", "btc")
    results_dir = f"results/{asset_name}"
    Path(results_dir).mkdir(parents=True, exist_ok=True)

    print(f"\n{'='*60}")
    print(f"  {asset_name.upper()} 5-Minute Strategy Backtest")
    print(f"  Yes price: {yes_price}¢   Bankroll: ${bankroll}")
    print(f"{'='*60}")

    # ── Load data ──────────────────────────────────────────────────────
    df_5m, df_1m = fetch_historical(
        symbol    = cfg["data"]["symbol"],
        days      = cfg["data"]["historical_days"],
        cache_dir = f"data/{asset_name}",
    )
    sessions = build_session_dataset(df_5m, df_1m)

    # ── Train/test split ───────────────────────────────────────────────
    split_idx  = int(len(sessions) * (1 - test_split))
    train_sess = sessions.iloc[:split_idx]
    test_sess  = sessions.iloc[split_idx:]
    print(f"\nTrain: {len(train_sess):,} sessions  |  Test: {len(test_sess):,} sessions")

    # ── Re-derive signals on TRAIN set only (no lookahead) ────────────
    thresholds  = cfg["analysis"]["thresholds"]
    min_samples = cfg["analysis"]["min_samples"]

    spike_res = analyze_thresholds(train_sess, thresholds, min_samples)
    spike_res["signal"] = "spike"
    net_res   = analyze_net_direction(train_sess, thresholds, min_samples)
    net_res["signal"]   = "net_move"

    all_signals = pd.concat([spike_res, net_res], ignore_index=True)
    best        = find_best_signals(all_signals, min_accuracy=0.55)

    print_results(best, "Signals (derived from train set)")

    # ── Backtest each signal on TEST set ──────────────────────────────
    print("\nRunning backtest on out-of-sample data …")
    summary = sweep_configs(
        sessions      = test_sess,
        analysis_results = best,
        initial_bankroll = bankroll,
        max_kelly     = max_kelly,
        fee_rate      = fee_rate,
        yes_price     = yes_price,
    )

    print_results(summary, "Backtest Summary — Out-of-Sample")

    summary.to_csv(f"{results_dir}/backtest_summary.csv", index=False)
    summary.to_json(f"{results_dir}/backtest_summary.json", orient="records", indent=2)
    print(f"\nSaved -> {results_dir}/backtest_summary.{{csv,json}}")

    # ── Detailed trade log for top signal ─────────────────────────────
    if not summary.empty:
        top = summary.iloc[0]
        print(f"\nTop signal (by Sharpe): threshold=${top['threshold']:.0f}, dir={top['direction']}, sharpe={top['sharpe']:.2f}")

        from src.analysis.backtester import BacktestConfig, Backtester
        no_price  = 100 - yes_price
        top_cfg = BacktestConfig(
            threshold          = top["threshold"],
            direction          = top["direction"],
            signal_type        = best[
                (best["threshold"] == top["threshold"]) &
                (best["direction"] == top["direction"])
            ].iloc[0].get("signal", "spike"),
            estimated_accuracy = top["est_accuracy"],
            yes_price_cents    = yes_price,
            no_price_cents     = no_price,
            initial_bankroll   = bankroll,
            max_kelly_fraction = max_kelly,
            fee_rate           = fee_rate,
        )
        bt     = Backtester(top_cfg)
        result = bt.run(test_sess)
        result.print_summary()
        result.save(f"{results_dir}/backtest_trades_{int(top['threshold'])}_{top['direction']}")


if __name__ == "__main__":
    main()
