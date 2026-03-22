"""
Step 3 — Live Trading
======================
Starts the live trading loop. Reads signals from results/momentum_analysis.json
(produced by run_analysis.py) and trades on Polymarket BTC 5-min markets.

IMPORTANT: Set dry_run: true in config.yaml until you have validated the
strategy and are comfortable with live execution.

Requirements:
  1. Run run_analysis.py first to generate the signal file.
  2. Copy .env.example → .env and add your POLYGON_PRIVATE_KEY.
  3. Fund your Polygon wallet with USDC.

Usage:
    python scripts/run_live.py
    python scripts/run_live.py --dry-run      # force dry run regardless of config
    python scripts/run_live.py --config config.yaml
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

import yaml
from src.trading.live_trader import run_live, load_config, load_signals, LiveTrader
import asyncio


def main() -> None:
    parser = argparse.ArgumentParser(description="BTC live trader")
    parser.add_argument("--config",       default="config.yaml")
    parser.add_argument("--signals",      default=None,
                        help="Path to momentum_analysis.json (default: results/{asset}/momentum_analysis.json)")
    parser.add_argument("--dry-run",      action="store_true",
                        help="Force dry run (log trades, no execution)")
    parser.add_argument("--bankroll",     type=float, default=None,
                        help="Override bankroll in USDC")
    args = parser.parse_args()

    cfg = load_config(args.config)
    asset_name = cfg.get("asset", {}).get("name", "btc")

    if args.signals is None:
        args.signals = f"results/{asset_name}/momentum_analysis.json"

    if args.dry_run:
        cfg["trading"]["dry_run"] = True
    if args.bankroll:
        cfg["trading"]["bankroll"] = args.bankroll

    dry = cfg["trading"].get("dry_run", True)
    print(f"\n{'='*60}")
    print(f"  {asset_name.upper()} 5-Minute Live Trader")
    print(f"  Mode: {'DRY RUN (no real trades)' if dry else '⚠ LIVE TRADING'}")
    print(f"{'='*60}\n")

    if not dry:
        confirm = input("Live trading is ENABLED. Type 'yes' to continue: ").strip()
        if confirm.lower() != "yes":
            print("Aborted.")
            return

    signals = load_signals(args.signals)
    print(f"Loaded {len(signals)} signals from {args.signals}")

    trader = LiveTrader(cfg, signals)
    try:
        asyncio.run(trader.run())
    except KeyboardInterrupt:
        print("\nStopped by user.")


if __name__ == "__main__":
    main()
