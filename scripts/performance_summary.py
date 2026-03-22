"""
Performance Summary
===================
For each trade log CSV, prints:
  - Trade counts (total / excluded outliers / unresolved / analyzed)
  - Prediction accuracy with Wilson 95% CI
  - One-sided binomial p-value (H0: win rate <= 50%)
  - Cumulative P&L, ROI, and average P&L per trade
  - Viability assessment

Outlier trades (price_cents == 1 or 99) are excluded — these fire on nearly-
resolved markets and distort accuracy.

Resolution source priority:
  1. poly_resolved_up  (set by verify_resolutions.py — Polymarket Gamma API)
  2. resolved_up       (fallback: live_trader Chainlink/Polymarket at candle close)
Trades with neither value populated are counted as unresolved and excluded from
accuracy and P&L.

Usage:
    python scripts/performance_summary.py                   # all logs/trades_*.csv
    python scripts/performance_summary.py --log logs/trades_eth.csv
    python scripts/performance_summary.py --min-trades 10  # lower threshold for assessment
"""

import argparse
import csv
import io
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


# ── Stats helpers ──────────────────────────────────────────────────────────────

def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple:
    """Wilson score 95% confidence interval for a proportion."""
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    denom = 1 + z ** 2 / n
    center = (p + z ** 2 / (2 * n)) / denom
    spread = z * math.sqrt(p * (1 - p) / n + z ** 2 / (4 * n ** 2)) / denom
    return (max(0.0, center - spread), min(1.0, center + spread))


def binomial_pvalue(wins: int, n: int, p0: float = 0.5) -> float:
    """
    One-sided p-value for H0: win_rate <= p0.
    Uses normal approximation with continuity correction.
    Small p → statistically significant edge above p0.
    """
    if n == 0:
        return 1.0
    p_hat = wins / n
    if p_hat <= p0:
        return 1.0
    se = math.sqrt(p0 * (1 - p0) / n)
    z = (p_hat - p0 - 0.5 / n) / se
    return 0.5 * math.erfc(z / math.sqrt(2))


def trades_to_verdict(wins: int, n: int, max_extra: int = 500) -> str:
    """
    Simulate adding trades at the current win rate until a definitive verdict
    (VIABLE or NO EDGE) is reached.  Returns a human-readable string.
    """
    if n == 0:
        return "N/A"
    current = assess(wins, n, binomial_pvalue(wins, n), *wilson_ci(wins, n))
    if current in ("VIABLE", "NO EDGE"):
        return "already reached"

    win_rate = wins / n

    for extra in range(1, max_extra + 1):
        nn = n + extra
        ww = round(wins + extra * win_rate)   # projected wins at current rate
        ww = min(ww, nn)
        cl, ch = wilson_ci(ww, nn)
        pv = binomial_pvalue(ww, nn)
        verdict = assess(ww, nn, pv, cl, ch)
        if verdict in ("VIABLE", "NO EDGE"):
            return f"~{extra} more  →  {verdict}  (proj. {ww/nn:.1%} win rate)"

    return f">{max_extra} more trades needed at current {win_rate:.1%} win rate"


def assess(wins: int, n: int, pval: float, ci_low: float, ci_high: float) -> str:
    """
    Returns a short assessment label.

    Thresholds (matching BTC live analysis standards):
      VIABLE      n>=50, p<0.05, ci_low>0.55  — statistically significant edge
      PROMISING   n>=20, p<0.10, ci_low>0.50  — encouraging but not yet proven
      NO EDGE     n>=30, ci_high<0.55          — enough data, no edge detected
      EARLY       n< 20                        — too few trades to assess
    """
    if n < 20:
        return "EARLY"
    if n >= 50 and pval < 0.05 and ci_low > 0.55:
        return "VIABLE"
    if pval < 0.10 and ci_low > 0.50:
        return "PROMISING"
    if n >= 30 and ci_high < 0.55:
        return "NO EDGE"
    return "WATCH"


# ── CSV helpers ────────────────────────────────────────────────────────────────

def _to_bool(val) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, float) and val != val:
        return None
    s = str(val).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    return None


def _to_float(val) -> float | None:
    try:
        f = float(val)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def read_csv_safe(path: Path) -> tuple:
    """Read CSV tolerating trailing commas. Returns (fieldnames, rows)."""
    raw = path.read_text(encoding="utf-8")
    reader = csv.DictReader(io.StringIO(raw))
    fieldnames = list(reader.fieldnames or [])
    n_cols = len(fieldnames)
    rows = []
    for row in reader:
        row.pop(None, None)
        rows.append({k: v for k, v in list(row.items())[:n_cols]})
    return fieldnames, rows


# ── Per-file analysis ──────────────────────────────────────────────────────────

def analyze_log(log_path: Path) -> dict | None:
    try:
        _, rows = read_csv_safe(log_path)
    except Exception as e:
        print(f"  ERROR reading {log_path.name}: {e}")
        return None

    if not rows:
        return None

    n_total      = 0
    n_excluded   = 0   # price_cents == 1 or 99 (near-resolved outliers)
    n_unresolved = 0   # no resolution available
    n_poly       = 0   # had poly_resolved_up
    n_fallback   = 0   # used resolved_up as fallback

    wins         = 0
    n_analyzed   = 0

    total_wagered = 0.0
    total_pnl     = 0.0

    # per-threshold buckets: accuracy value → {wins, n, wagered, pnl}
    by_threshold: dict = {}

    for row in rows:
        n_total += 1

        price_cents = _to_float(row.get("price_cents"))

        # Exclude near-resolved outlier trades
        if price_cents is not None and (price_cents <= 1.0 or price_cents >= 99.0):
            n_excluded += 1
            continue

        # Determine resolution — poly first, then fallback
        poly_res   = _to_bool(row.get("poly_resolved_up", ""))
        logged_res = _to_bool(row.get("resolved_up", ""))

        if poly_res is not None:
            resolved_up = poly_res
            n_poly += 1
        elif logged_res is not None:
            resolved_up = logged_res
            n_fallback += 1
        else:
            n_unresolved += 1
            continue

        direction = str(row.get("direction", "")).upper().strip()
        won = (
            (direction == "UP"   and     resolved_up) or
            (direction == "DOWN" and not resolved_up)
        )

        bet_usdc      = _to_float(row.get("bet_usdc"))      or 0.0
        net_contracts = _to_float(row.get("net_contracts")) or 0.0

        pnl = (net_contracts - bet_usdc) if won else -bet_usdc

        n_analyzed    += 1
        wins          += int(won)
        total_wagered += bet_usdc
        total_pnl     += pnl

        # Bucket by signal accuracy (round to 4dp to avoid float noise)
        acc = _to_float(row.get("accuracy"))
        if acc is not None:
            key = round(acc, 4)
            if key not in by_threshold:
                by_threshold[key] = {"wins": 0, "n": 0, "wagered": 0.0, "pnl": 0.0}
            by_threshold[key]["wins"]    += int(won)
            by_threshold[key]["n"]       += 1
            by_threshold[key]["wagered"] += bet_usdc
            by_threshold[key]["pnl"]     += pnl

    return {
        "file":         log_path.name,
        "n_total":      n_total,
        "n_excluded":   n_excluded,
        "n_unresolved": n_unresolved,
        "n_poly":       n_poly,
        "n_fallback":   n_fallback,
        "n_analyzed":   n_analyzed,
        "wins":         wins,
        "total_wagered": total_wagered,
        "total_pnl":    total_pnl,
        "by_threshold": by_threshold,
    }


def print_summary(result: dict) -> None:
    file         = result["file"]
    n_total      = result["n_total"]
    n_excluded   = result["n_excluded"]
    n_unresolved = result["n_unresolved"]
    n_poly       = result["n_poly"]
    n_fallback   = result["n_fallback"]
    n_analyzed   = result["n_analyzed"]
    wins         = result["wins"]
    wagered      = result["total_wagered"]
    pnl          = result["total_pnl"]

    losses = n_analyzed - wins
    win_rate = wins / n_analyzed if n_analyzed else 0.0
    ci_low, ci_high = wilson_ci(wins, n_analyzed)
    pval = binomial_pvalue(wins, n_analyzed)
    verdict = assess(wins, n_analyzed, pval, ci_low, ci_high)
    roi = (pnl / wagered * 100) if wagered > 0 else 0.0
    avg_pnl = pnl / n_analyzed if n_analyzed else 0.0

    verdict_fmt = {
        "VIABLE":    "✅ VIABLE",
        "PROMISING": "⚠️  PROMISING",
        "WATCH":     "⏳ WATCH",
        "NO EDGE":   "❌ NO EDGE",
        "EARLY":     "⬜ EARLY",
    }.get(verdict, verdict)

    # Resolution source breakdown
    src_parts = []
    if n_poly > 0:
        src_parts.append(f"{n_poly} Polymarket API")
    if n_fallback > 0:
        src_parts.append(f"{n_fallback} logged fallback")
    src_str = ", ".join(src_parts) if src_parts else "none"

    print(f"\n{'─'*58}")
    print(f"  {file}")
    print(f"{'─'*58}")
    print(f"  Trades   total={n_total}  excluded={n_excluded}  "
          f"unresolved={n_unresolved}  analyzed={n_analyzed}")
    print(f"  Source   {src_str}")
    print()
    print(f"  Win rate   {win_rate:.1%}  ({wins}W / {losses}L)")
    print(f"  Wilson CI  [{ci_low:.1%}, {ci_high:.1%}]  (95%)")
    print(f"  p-value    {pval:.4f}  (one-sided vs 50%)")
    print()
    print(f"  P&L        ${pnl:+.2f}  (wagered ${wagered:.2f}, ROI {roi:+.1f}%)")
    print(f"  Avg/trade  ${avg_pnl:+.3f}")
    print()
    print(f"  Assessment {verdict_fmt}")
    print(f"  To verdict  {trades_to_verdict(wins, n_analyzed)}")


# ── Per-threshold breakdown ────────────────────────────────────────────────────

def print_threshold_breakdown(result: dict) -> None:
    """
    Show accuracy, win rate, P&L, and verdict for each signal-accuracy bucket.
    Rows are sorted by signal accuracy ascending so you can see which thresholds
    are dragging down overall performance and what happens if you cut them.
    """
    by_threshold = result.get("by_threshold", {})
    if not by_threshold:
        print("  (no accuracy data in log)")
        return

    overall_wr = result["wins"] / result["n_analyzed"] if result["n_analyzed"] else 0.0

    print(f"\n  {'Signal acc':>10}  {'N':>4}  {'W':>4}  {'WinRate':>8}  {'CI Low':>7}  {'p-val':>7}  {'P&L':>9}  {'ROI':>7}  vs overall  Assessment")
    print(f"  {'─'*105}")

    running_wins    = 0
    running_n       = 0
    running_wagered = 0.0
    running_pnl     = 0.0

    for acc in sorted(by_threshold.keys()):
        b  = by_threshold[acc]
        w  = b["wins"]
        n  = b["n"]
        wg = b["wagered"]
        pl = b["pnl"]

        wr  = w / n if n else 0.0
        cl, ch = wilson_ci(w, n)
        pv  = binomial_pvalue(w, n)
        roi = (pl / wg * 100) if wg > 0 else 0.0
        vrd = assess(w, n, pv, cl, ch)

        delta = wr - overall_wr
        delta_str = f"{delta:+.1%}"

        running_wins    += w
        running_n       += n
        running_wagered += wg
        running_pnl     += pl

        print(
            f"  {acc:>10.4f}  {n:>4}  {w:>4}  {wr:>7.1%}  {cl:>6.1%}  {pv:>7.4f}  "
            f"${pl:>+8.2f}  {roi:>+6.1f}%  {delta_str:>10}  {vrd}"
        )

    # Show what overall looks like if you kept only the top bucket(s)
    print(f"\n  ── Cumulative (high-to-low accuracy cutoff) ──")
    print(f"  {'Min acc':>10}  {'N':>4}  {'W':>4}  {'WinRate':>8}  {'CI Low':>7}  {'p-val':>7}  {'P&L':>9}  {'ROI':>7}  Assessment")
    print(f"  {'─'*85}")

    cum_wins = 0
    cum_n    = 0
    cum_wag  = 0.0
    cum_pnl  = 0.0

    for acc in sorted(by_threshold.keys(), reverse=True):
        b = by_threshold[acc]
        cum_wins += b["wins"]
        cum_n    += b["n"]
        cum_wag  += b["wagered"]
        cum_pnl  += b["pnl"]

        wr  = cum_wins / cum_n if cum_n else 0.0
        cl, ch = wilson_ci(cum_wins, cum_n)
        pv  = binomial_pvalue(cum_wins, cum_n)
        roi = (cum_pnl / cum_wag * 100) if cum_wag > 0 else 0.0
        vrd = assess(cum_wins, cum_n, pv, cl, ch)

        print(
            f"  {acc:>10.4f}  {cum_n:>4}  {cum_wins:>4}  {wr:>7.1%}  {cl:>6.1%}  {pv:>7.4f}  "
            f"${cum_pnl:>+8.2f}  {roi:>+6.1f}%  {vrd}"
        )


# ── Multi-file aggregate ───────────────────────────────────────────────────────

def print_aggregate_table(results: list[dict]) -> None:
    """Print a compact comparison table across all files."""
    if not results:
        return

    print(f"\n{'='*80}")
    print(f"  AGGREGATE SUMMARY")
    print(f"{'='*80}")

    header = f"{'Asset':<18} {'N':>5} {'Wins':>5} {'WinRate':>8} {'CI Low':>7} {'CI High':>8} {'p-val':>7} {'P&L':>9} {'ROI':>7}  Assessment"
    print(f"\n  {header}")
    print(f"  {'─'*78}")

    for r in results:
        n   = r["n_analyzed"]
        w   = r["wins"]
        wr  = w / n if n else 0.0
        cl, ch = wilson_ci(w, n)
        pv  = binomial_pvalue(w, n)
        pnl = r["total_pnl"]
        wag = r["total_wagered"]
        roi = (pnl / wag * 100) if wag > 0 else 0.0
        vrd = assess(w, n, pv, cl, ch)

        asset = r["file"].replace("trades_", "").replace(".csv", "")
        pnl_str = f"${pnl:+.2f}"
        roi_str = f"{roi:+.1f}%"

        print(
            f"  {asset:<18} {n:>5} {w:>5} {wr:>7.1%}  {cl:>6.1%}  {ch:>7.1%}  "
            f"{pv:>6.4f}  {pnl_str:>9}  {roi_str:>7}  {vrd}"
        )

    print()


# ── Entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Performance summary for trade log CSVs"
    )
    parser.add_argument(
        "--log", default=None,
        help="Path to a single trade log CSV (default: all logs/trades_*.csv)"
    )
    parser.add_argument(
        "--min-trades", type=int, default=20,
        help="Minimum resolved trades to include in aggregate table (default: 20)"
    )
    parser.add_argument(
        "--by-threshold", action="store_true",
        help="Show per-signal-accuracy breakdown and cumulative cutoff analysis"
    )
    args = parser.parse_args()

    if args.log:
        paths = [Path(args.log)]
    else:
        paths = sorted(Path("logs").glob("trades_*.csv"))

    if not paths:
        print("No trade log files found in logs/.")
        sys.exit(1)

    results = []
    for p in paths:
        result = analyze_log(p)
        if result:
            print_summary(result)
            if args.by_threshold:
                print_threshold_breakdown(result)
            results.append(result)

    if len(results) > 1:
        # Filter to files with enough data for the aggregate table
        filtered = [r for r in results if r["n_analyzed"] >= args.min_trades]
        print_aggregate_table(filtered)


if __name__ == "__main__":
    main()
