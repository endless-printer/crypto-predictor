# BTC Predictor — Polymarket 5-Minute Momentum Trader

A statistical momentum trading system for Polymarket's crypto Up/Down 5-minute markets. Detects first-minute (or first-two-minute) price moves via Chainlink, sizes bets with Kelly Criterion, and tracks all trades in per-asset CSV logs.

---

## Overview

The system works in four stages:

```
1. run_analysis      →  derive signals from historical data (in-sample)
2. run_backtest      →  validate signals on held-out data (out-of-sample)
3. run_live          →  trade live (or dry-run) using those signals
4. verify_resolutions / performance_summary  →  track and evaluate results
```

Each stage has a **1-minute window** variant (default) and a **2-minute window** variant (`_2m` suffix). The 2m signal observes the first two minutes of each 5-minute candle instead of one, and is 7–10 percentage points more accurate across all assets.

---

## Directory Structure

```
configs/
  btc.yaml              ← 1m live trader config
  btc_live_2m.yaml      ← 2m live trader config
  btc_2m.yaml           ← 2m analysis-only config (no trading section)
  eth.yaml, eth_live_2m.yaml, eth_2m.yaml
  sol.yaml, sol_live_2m.yaml, sol_2m.yaml
  xrp.yaml, xrp_live_2m.yaml, xrp_2m.yaml
  doge.yaml, doge_live_2m.yaml, doge_2m.yaml
  bnb.yaml, bnb_live_2m.yaml, bnb_2m.yaml

scripts/
  run_analysis.py       ← Step 1: in-sample signal analysis (1m window)
  run_analysis_2m.py    ← Step 1: in-sample signal analysis (2m window)
  run_backtest.py       ← Step 2: out-of-sample backtest (1m window)
  run_backtest_2m.py    ← Step 2: out-of-sample backtest (2m window)
  run_live.py           ← Step 3: live / dry-run trading
  verify_resolutions.py ← Step 4a: back-fill & correct resolutions via Polymarket API
  performance_summary.py← Step 4b: accuracy, P&L, and viability metrics
  verify_feeds.py       ← Utility: confirm Chainlink feed addresses are correct

results/
  btc/                  ← 1m signal files used by the live trader
  btc_2m/               ← 2m signal files used by the 2m live trader
  eth/, eth_2m/, ...

logs/
  trades_btc.csv        ← 1m trade log
  trades_btc_2m.csv     ← 2m trade log (separate bankroll)
  trades_eth.csv, trades_eth_2m.csv, ...
```

---

## Prerequisites

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in POLY_SIGNING_KEY when going live
```

---

## Step 1 — Signal Analysis

Fetches 90 days of historical data from Bybit and measures how accurately first-minute (or first-two-minute) price moves predict the final 5-minute direction.

### 1-Minute Window

```bash
# BTC (default config)
python scripts/run_analysis.py

# Any other asset
python scripts/run_analysis.py --config configs/eth.yaml
python scripts/run_analysis.py --config configs/sol.yaml
python scripts/run_analysis.py --config configs/xrp.yaml
python scripts/run_analysis.py --config configs/doge.yaml
python scripts/run_analysis.py --config configs/bnb.yaml

# Options
python scripts/run_analysis.py --days 180        # use more history
python scripts/run_analysis.py --refresh         # force re-download cached data
```

**Output:** `results/{asset}/momentum_analysis.json` — this is the signal file read by the live trader.

### 2-Minute Window

```bash
python scripts/run_analysis_2m.py --config configs/btc_2m.yaml
python scripts/run_analysis_2m.py --config configs/eth_2m.yaml
python scripts/run_analysis_2m.py --config configs/sol_2m.yaml
python scripts/run_analysis_2m.py --config configs/xrp_2m.yaml
python scripts/run_analysis_2m.py --config configs/doge_2m.yaml
python scripts/run_analysis_2m.py --config configs/bnb_2m.yaml
```

**Output:** `results/{asset}_2m/momentum_analysis.json` — read by the 2m live trader.

### What the output means

Each row in the results table is one (threshold, direction) signal:

| Column | Description |
|--------|-------------|
| `threshold` | Minimum price move in $ to trigger the signal |
| `direction` | UP or DOWN |
| `accuracy` | % of qualifying sessions where the prediction was correct |
| `ci_low / ci_high` | Wilson 95% confidence interval on accuracy |
| `n_samples` | Number of qualifying sessions in the dataset |
| `signal` | `spike` (max move) or `net_move` (close vs open) |

**Use the `net_move` signal.** It is consistently 7–10pp more accurate than `spike` at every threshold.

---

## Step 2 — Backtest

Validates signals on a **held-out 30% test set** (chronological split — signals are derived on the first 70% of data only, then tested on the final 30%). This prevents look-ahead bias.

### 1-Minute Window

```bash
python scripts/run_backtest.py
python scripts/run_backtest.py --config configs/eth.yaml
python scripts/run_backtest.py --yes-price 55 --bankroll 500
```

### 2-Minute Window

```bash
python scripts/run_backtest_2m.py --config configs/btc_2m.yaml
python scripts/run_backtest_2m.py --config configs/eth_2m.yaml
python scripts/run_backtest_2m.py --config configs/sol_2m.yaml
python scripts/run_backtest_2m.py --config configs/xrp_2m.yaml
python scripts/run_backtest_2m.py --config configs/doge_2m.yaml
python scripts/run_backtest_2m.py --config configs/bnb_2m.yaml
```

**Output:** `results/{asset}_2m/backtest_summary_2m.{csv,json}`

### Interpreting backtest results

> **Ignore the P&L numbers.** They are astronomical because of compounding Kelly across thousands of trades — they are not representative of real returns.

The meaningful metric is the **OOS win rate** column. Compare it to the in-sample accuracy from Step 1:

- Win rate close to or above in-sample accuracy → signal is not overfit, safe to trade
- Win rate significantly below in-sample → signal may be overfit, re-evaluate thresholds

The 2m backtest results across all assets showed OOS win rates matching or beating in-sample at every threshold, which is the expected behavior of a robust signal.

---

## Step 3 — Live Trading

### Config file structure

Each live trader config has five sections:

```yaml
asset:
  name: "eth_2m"          # determines trade log filename: logs/trades_eth_2m.csv
                           # and signal file path: results/eth_2m/momentum_analysis.json

data:
  symbol: "ETHUSDT"        # Bybit/Binance symbol for historical data

chainlink:
  feed_address: "0x..."    # Polygon mainnet Chainlink price feed address
  polygon_rpc: "..."       # RPC endpoint

polymarket:
  slug_prefix: "eth-updown-5m"   # prefix used to construct market slugs

analysis:
  first_minute_seconds: 120      # 60 for 1m window, 120 for 2m window
  thresholds: [...]

trading:
  dry_run: true            # ← KEY FLAG (see below)
  bankroll: 100.0          # USDC to trade with
  bankroll_mode: "fixed"   # "fixed" keeps bankroll constant; "compounding" reinvests
  max_kelly_fraction: 0.20 # cap on Kelly bet size (20% of bankroll per trade)
  signal_window_seconds: 120     # must match first_minute_seconds
  min_accuracy_threshold: 0.76   # minimum signal accuracy to place a trade
```

### Dry-run mode

All configs ship with `dry_run: true`. In this mode trades are simulated — orders are logged to CSV but never submitted to Polymarket.

```bash
# Dry run (default — safe to run immediately)
python scripts/run_live.py --config configs/eth_live_2m.yaml

# Force dry run regardless of config setting
python scripts/run_live.py --config configs/eth_live_2m.yaml --dry-run

# Override bankroll for a test session
python scripts/run_live.py --config configs/btc.yaml --bankroll 50
```

The bot:
1. Waits for the next 5-minute candle boundary
2. Opens a Chainlink price feed connection at candle open
3. Monitors price for `signal_window_seconds` (60s or 120s)
4. If the move exceeds a threshold with a matching signal, places a bet
5. Waits for candle close, resolves via Polymarket Gamma API
6. Logs the full trade record to `logs/trades_{asset_name}.csv`

### Going live

1. **Complete dry-run validation** — accumulate 50+ trades with consistent positive edge (see Step 4)
2. **Fund a dedicated Polygon wallet** — never use your main wallet
3. **Set your private key:**
   ```
   # .env
   POLY_SIGNING_KEY=0xyour_dedicated_wallet_private_key
   ```
4. **Set `dry_run: false`** in the config, or leave it `true` and use `--dry-run` to override
5. **Verify Chainlink feeds** are reading correctly (see Utilities)
6. **Run the bot:**
   ```bash
   python scripts/run_live.py --config configs/btc.yaml
   ```
   You will be prompted to type `yes` to confirm live execution.

### Running multiple assets in parallel

Each bot instance is independent — different config, different trade log, different bankroll. Run each in a separate terminal or process manager:

```bash
# Terminal 1 — BTC 1m
python scripts/run_live.py --config configs/btc.yaml

# Terminal 2 — BTC 2m (same markets, independent bankroll)
python scripts/run_live.py --config configs/btc_live_2m.yaml

# Terminal 3 — ETH 2m
python scripts/run_live.py --config configs/eth_live_2m.yaml
```

**Important:** The 1m and 2m bots for the same asset trade the same Polymarket markets. They use separate bankrolls and separate trade logs, but are sizing into the same positions.

---

## Step 4a — Verify Resolutions

Fetches the authoritative resolution for every logged trade from the Polymarket Gamma API and corrects any mismatches in `resolved_up` and `won`. Also appends three new columns to each CSV:

| Column | Source | Description |
|--------|--------|-------------|
| `poly_resolved_up` | `outcomePrices` | True if market resolved UP, False if DOWN |
| `poly_final_price` | `eventMetadata.finalPrice` | The closing price used by Polymarket for settlement |
| `poly_price_to_beat` | `eventMetadata.priceToBeat` | The opening price threshold |

```bash
# Preview all changes without writing (recommended first run)
python scripts/verify_resolutions.py --dry-run

# Preview with every slug shown
python scripts/verify_resolutions.py --dry-run --verbose

# Run on all log files
python scripts/verify_resolutions.py

# Run on a single file
python scripts/verify_resolutions.py --log logs/trades_eth.csv

# Debug a specific slug — dumps raw API response
python scripts/verify_resolutions.py --debug-slug eth-updown-5m-1742479500
```

**How slugs are constructed:**
The market slug is derived from the trade's `timestamp` column — the timestamp is floored to the nearest 5-minute boundary to get the candle open Unix timestamp:

```
eth-updown-5m-{unix_open_ts}
e.g. eth-updown-5m-1774135500  (SOL March 21, 7:25PM–7:30PM UTC)
```

**Run this before `performance_summary.py`** to ensure all resolutions are accurate.

---

## Step 4b — Performance Summary

Prints accuracy, P&L, and statistical viability metrics for each trade log.

```bash
# All log files
python scripts/performance_summary.py

# Single file
python scripts/performance_summary.py --log logs/trades_btc.csv

# Lower the minimum resolved-trade threshold for the aggregate table
python scripts/performance_summary.py --min-trades 10
```

### Sample output

```
──────────────────────────────────────────────────────────
  trades_btc.csv
──────────────────────────────────────────────────────────
  Trades   total=42  excluded=1  unresolved=2  analyzed=39
  Source   39 Polymarket API, 0 logged fallback

  Win rate   69.2%  (27W / 12L)
  Wilson CI  [52.4%, 82.5%]  (95%)
  p-value    0.0174  (one-sided vs 50%)

  P&L        +$80.50  (wagered $412.30, ROI +19.5%)
  Avg/trade  +$2.064

  Assessment ✅ VIABLE
```

### Assessment criteria

| Label | Criteria |
|-------|----------|
| ✅ VIABLE | n ≥ 50, p-value < 0.05, CI low > 55% — statistically significant edge |
| ⚠️ PROMISING | n ≥ 20, p-value < 0.10, CI low > 50% — encouraging, not yet proven |
| ⏳ WATCH | Somewhere in between — accumulate more trades |
| ❌ NO EDGE | n ≥ 30, CI high < 55% — enough data to conclude no edge |
| ⬜ EARLY | n < 20 — too few trades to assess |

**Outlier trades** (price_cents = 1 or 99) are excluded from all metrics. These fire when the bot starts inside a nearly-resolved candle and do not reflect real signal performance.

**Resolution priority:** `poly_resolved_up` (from `verify_resolutions.py`) is used first. If not available, falls back to the `resolved_up` column logged at trade close.

---

## Utilities

### verify_feeds.py

Confirms every Chainlink feed address in your config files is reading the correct asset pair. Run this before going live.

```bash
# Check all configs
python scripts/verify_feeds.py

# Check a specific config
python scripts/verify_feeds.py configs/eth.yaml
```

---

## Recommended Workflow

### Setting up a new asset

```bash
# 1. Run 2m analysis
python scripts/run_analysis_2m.py --config configs/eth_2m.yaml

# 2. Validate out-of-sample
python scripts/run_backtest_2m.py --config configs/eth_2m.yaml

# 3. Start dry-run bot
python scripts/run_live.py --config configs/eth_live_2m.yaml

# 4. After accumulating trades, verify resolutions
python scripts/verify_resolutions.py --log logs/trades_eth_2m.csv

# 5. Check performance
python scripts/performance_summary.py --log logs/trades_eth_2m.csv
```

### Ongoing monitoring

```bash
# Verify and fix all log files
python scripts/verify_resolutions.py

# Full performance report
python scripts/performance_summary.py
```

### Re-generating signals (monthly or after major regime change)

```bash
# Force fresh data download and re-run analysis
python scripts/run_analysis_2m.py --config configs/btc_2m.yaml --refresh

# Restart the live trader to pick up new signals
python scripts/run_live.py --config configs/btc_live_2m.yaml
```

---

## Key Design Decisions

- **2m window is preferred over 1m** — 7–10pp accuracy improvement, robust OOS validation across all 6 assets
- **net_move signal over spike** — more accurate at every threshold; uses 2-minute close vs open rather than max excursion
- **Polymarket API for resolution** — Chainlink is used only for the signal (open price); Polymarket's `outcomePrices` is authoritative for settlement
- **Fixed bankroll mode** — consistent bet sizing regardless of P&L; switch to `compounding` only after confirming sustained edge over 100+ trades
- **BTC only confirmed live-ready** — 69.2% win rate over 39 clean trades (p=0.017). All other assets need 50+ clean trades with verified Polymarket resolutions before going live.



Possibles:
BTC - need more trades to confirm edge
BTC_2m - need more trades to confirm edge
DOGE_2m - need more trades to confirm edge



Unclear:
BNB need more trades to confirm no edge
ETH - but only trading top signals
ETH_2m - only on top signals
SOL - need more trades to confirm no edge
SOL_2m - need more trades to confirm no edge
XRP_2m - need more trades to confirm no edge





Nos:
DOGE
XRP





