"""
2-Minute Signal Window Backtest
================================
Same methodology as run_backtest.py but uses the first TWO minutes of each
5-minute candle as the signal window instead of one.

Signals are derived on the train set (70% by default), then validated on the
held-out test set (30%). Uses the same backtester engine as run_backtest.py.

Outputs:
  - results/{asset}_2m/backtest_summary_2m.{csv,json}
  - results/{asset}_2m/backtest_trades_<threshold>_<direction>_2m.csv

Usage:
    python scripts/run_backtest_2m.py
    python scripts/run_backtest_2m.py --config configs/btc_2m.yaml
    python scripts/run_backtest_2m.py --yes-price 55 --bankroll 500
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
)
from src.analysis.backtester import (
    BacktestConfig,
    Backtester,
    sweep_configs,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC 5-min strategy backtester — 2-minute signal window")
    parser.add_argument("--config",    default="configs/btc_2m.yaml")
    parser.add_argument("--yes-price", type=float, default=None,
                        help="Simulated Yes ask price in cents (default from config)")
    parser.add_argument("--bankroll",  type=float, default=None)
    parser.add_argument("--max-kelly", type=float, default=None)
    args = parser.parse_args()

    with open(args.config) as f:
        cfg = yaml.safe_load(f)

    # btc_2m.yaml is analysis-only and doesn't have backtest/trading sections,
    # so fall back to sensible defaults for any missing keys.
    bt_cfg    = cfg.get("backtest", {})
    yes_price = args.yes_price or bt_cfg.get("assumed_yes_price", 60)
    bankroll  = args.bankroll  or bt_cfg.get("initial_bankroll",  1000.0)
    max_kelly = args.max_kelly or bt_cfg.get("max_kelly_fraction", 0.25)
    fee_rate  = bt_cfg.get("fee_rate",   0.05)
    test_split = bt_cfg.get("test_split", 0.30)

    asset_name  = cfg.get("asset", {}).get("name", "btc")
    results_dir = f"results/{asset_name}_2m"
    Path(results_dir).mkdir(parents=True, exist_ok=True)

    thresholds  = cfg["analysis"]["thresholds"]
    min_samples = cfg["analysis"]["min_samples"]

    print(f"\n{'='*60}")
    print(f"  {asset_name.upper()} 5-Minute Strategy Backtest — 2-Minute Window")
    print(f"  Yes price: {yes_price}¢   Bankroll: ${bankroll}   Test split: {test_split:.0%}")
    print(f"{'='*60}")

    # ── Load data ──────────────────────────────────────────────────────
    df_5m, df_1m = fetch_historical(
        symbol    = cfg["data"]["symbol"],
        days      = cfg["data"]["historical_days"],
        cache_dir = f"data/{asset_name}",
    )
    sessions_2m = build_session_dataset_2m(df_5m, df_1m)
    print(f"\nTotal sessions: {len(sessions_2m):,}")

    # Rename 2m columns to the names the backtester expects
    sessions = sessions_2m.rename(columns={
        "move_up_2m":   "move_up_1m",
        "move_down_2m": "move_down_1m",
        "net_move_2m":  "net_move_1m",
    })

    # ── Train/test split (chronological) ──────────────────────────────
    split_idx  = int(len(sessions) * (1 - test_split))
    train_sess = sessions.iloc[:split_idx]
    test_sess  = sessions.iloc[split_idx:]
    print(f"Train: {len(train_sess):,} sessions  |  Test: {len(test_sess):,} sessions")

    # ── Derive signals on TRAIN set only ──────────────────────────────
    spike_res = analyze_thresholds(train_sess, thresholds, min_samples)
    spike_res["signal"] = "spike"
    net_res   = analyze_net_direction(train_sess, thresholds, min_samples)
    net_res["signal"]   = "net_move"

    all_signals = pd.concat([spike_res, net_res], ignore_index=True)
    best        = find_best_signals(all_signals, min_accuracy=0.55)

    print_results(best, "Signals derived from train set (2m window)")

    # ── Backtest each signal on TEST set ──────────────────────────────
    print("\nRunning backtest on out-of-sample data ...")
    summary = sweep_configs(
        sessions         = test_sess,
        analysis_results = best,
        initial_bankroll = bankroll,
        max_kelly        = max_kelly,
        fee_rate         = fee_rate,
        yes_price        = yes_price,
    )

    print_results(summary, "Backtest Summary — Out-of-Sample (2m window)")

    summary.to_csv(f"{results_dir}/backtest_summary_2m.csv", index=False)
    summary.to_json(f"{results_dir}/backtest_summary_2m.json", orient="records", indent=2)
    print(f"\nSaved -> {results_dir}/backtest_summary_2m.{{csv,json}}")

    # ── Detailed trade log for top signal ─────────────────────────────
    if not summary.empty:
        top = summary.iloc[0]
        print(f"\nTop signal (by Sharpe): threshold=${top['threshold']:.0f}, "
              f"dir={top['direction']}, sharpe={top['sharpe']:.2f}")

        no_price = 100 - yes_price
        top_signal_row = best[
            (best["threshold"] == top["threshold"]) &
            (best["direction"] == top["direction"])
        ]
        signal_type = top_signal_row.iloc[0].get("signal", "spike") if not top_signal_row.empty else "spike"

        top_cfg = BacktestConfig(
            threshold          = top["threshold"],
            direction          = top["direction"],
            signal_type        = signal_type,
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
        result.save(
            f"{results_dir}/backtest_trades_{int(top['threshold'])}_{top['direction']}_2m"
        )


if __name__ == "__main__":
    main()
