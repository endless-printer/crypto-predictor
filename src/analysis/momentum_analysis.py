"""
First-Minute Momentum Analysis
================================
Replicates the X-post methodology:

  For each dollar threshold T (e.g. $50, $75, $100 …):
    - Find all 5-min sessions where BTC moved ≥ T from the open
      within the first minute (in either direction).
    - Split into:
        • "Early UP"   — price rose ≥ T above open in first minute
        • "Early DOWN" — price fell ≥ T below open in first minute
    - For each group, measure what % of sessions ultimately closed
      in the same direction as the early move (prediction accuracy).
    - Report sample size, accuracy, confidence interval, and edge
      assuming a 50-cent Yes/No market.

Key output columns in the results table:
  threshold       : dollar move threshold (e.g. 50)
  direction       : "UP" or "DOWN"
  n_samples       : number of sessions in this bucket
  n_correct       : sessions where prediction was right
  accuracy        : n_correct / n_samples
  ci_low / ci_high: 95% Wilson confidence interval
  edge_at_55      : expected value if Yes/No costs 55¢ (typical ask)
  edge_at_60      : expected value if Yes/No costs 60¢
"""

import json
from pathlib import Path
import numpy as np
import pandas as pd
from scipy import stats


# ── Wilson confidence interval ────────────────────────────────────────────────

def wilson_ci(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Return (low, high) Wilson score confidence interval for a proportion."""
    if n == 0:
        return (0.0, 0.0)
    p_hat = successes / n
    centre = (p_hat + z**2 / (2 * n)) / (1 + z**2 / n)
    margin = (z / (1 + z**2 / n)) * np.sqrt(p_hat * (1 - p_hat) / n + z**2 / (4 * n**2))
    return (max(0.0, centre - margin), min(1.0, centre + margin))


# ── Edge calculation (prediction market) ─────────────────────────────────────

def edge(accuracy: float, price_cents: float) -> float:
    """
    Expected value of buying a Yes contract at `price_cents` cents (0-100).
    Pays out 100 cents if correct, 0 if wrong.
    EV = accuracy * 100 - price_cents
    Edge = EV / price_cents  (fractional edge)
    """
    ev = accuracy * 100 - price_cents
    return ev / price_cents


# ── Core analysis ─────────────────────────────────────────────────────────────

def analyze_thresholds(
    sessions: pd.DataFrame,
    thresholds: list[float],
    min_samples: int = 50,
) -> pd.DataFrame:
    """
    Run the full threshold analysis on the session dataset.

    Parameters
    ----------
    sessions : DataFrame produced by binance_fetcher.build_session_dataset()
    thresholds : list of dollar thresholds to test
    min_samples : discard buckets with fewer than this many observations

    Returns
    -------
    DataFrame with one row per (threshold, direction) pair
    """
    records = []

    for threshold in sorted(thresholds):
        for direction in ("UP", "DOWN"):
            if direction == "UP":
                # Early move: price rose ≥ threshold above open within first minute
                mask = sessions["move_up_1m"] >= threshold
                # Correct prediction: session closed UP (close > open)
                correct_mask = mask & sessions["session_up"]
            else:
                # Early move: price fell ≥ threshold below open within first minute
                mask = sessions["move_down_1m"] >= threshold
                # Correct prediction: session closed DOWN (close < open)
                correct_mask = mask & ~sessions["session_up"]

            n = int(mask.sum())
            n_correct = int(correct_mask.sum())

            if n < min_samples:
                continue

            accuracy = n_correct / n
            ci_low, ci_high = wilson_ci(n_correct, n)

            records.append({
                "threshold":  threshold,
                "direction":  direction,
                "n_samples":  n,
                "n_correct":  n_correct,
                "accuracy":   round(accuracy, 4),
                "ci_low":     round(ci_low, 4),
                "ci_high":    round(ci_high, 4),
                "edge_at_55": round(edge(accuracy, 55), 4),
                "edge_at_60": round(edge(accuracy, 60), 4),
                "edge_at_65": round(edge(accuracy, 65), 4),
            })

    return pd.DataFrame(records)


def analyze_net_direction(
    sessions: pd.DataFrame,
    thresholds: list[float],
    min_samples: int = 50,
) -> pd.DataFrame:
    """
    Alternative: use the NET 1-minute move to predict direction.
    If net_move_1m > +threshold → predict UP
    If net_move_1m < -threshold → predict DOWN

    This is subtler — it requires the price to have drifted, not just spiked.
    """
    records = []

    for threshold in sorted(thresholds):
        for direction in ("UP", "DOWN"):
            if direction == "UP":
                mask = sessions["net_move_1m"] >= threshold
                correct_mask = mask & sessions["session_up"]
            else:
                mask = sessions["net_move_1m"] <= -threshold
                correct_mask = mask & ~sessions["session_up"]

            n = int(mask.sum())
            n_correct = int(correct_mask.sum())
            if n < min_samples:
                continue

            accuracy = n_correct / n
            ci_low, ci_high = wilson_ci(n_correct, n)

            records.append({
                "threshold":  threshold,
                "direction":  direction,
                "signal":     "net_move",
                "n_samples":  n,
                "n_correct":  n_correct,
                "accuracy":   round(accuracy, 4),
                "ci_low":     round(ci_low, 4),
                "ci_high":    round(ci_high, 4),
                "edge_at_55": round(edge(accuracy, 55), 4),
                "edge_at_60": round(edge(accuracy, 60), 4),
                "edge_at_65": round(edge(accuracy, 65), 4),
            })

    return pd.DataFrame(records)


def time_decay_analysis(
    sessions: pd.DataFrame,
    threshold: float = 50.0,
    time_bins_seconds: list[int] | None = None,
) -> pd.DataFrame:
    """
    For a fixed dollar threshold, analyze how accuracy changes depending
    on HOW EARLY in the first minute the move happened.

    Uses `net_move_1m` as a proxy (since we only have 1m resolution on Binance).
    For sub-minute resolution you'd need tick data.

    Returns a DataFrame showing accuracy at each time bin.
    """
    # With 1-min binance data we can only do "within first minute" vs "rest"
    # This function is a placeholder that reports the baseline accuracy
    mask_up   = sessions["net_move_1m"] >= threshold
    mask_down = sessions["net_move_1m"] <= -threshold

    results = []
    for label, mask, up in [("UP", mask_up, True), ("DOWN", mask_down, False)]:
        sub = sessions[mask]
        if len(sub) == 0:
            continue
        correct = (sub["session_up"] == up).sum()
        accuracy = correct / len(sub)
        ci_low, ci_high = wilson_ci(int(correct), len(sub))
        results.append({
            "signal":    label,
            "n_samples": len(sub),
            "accuracy":  round(accuracy, 4),
            "ci_low":    round(ci_low, 4),
            "ci_high":   round(ci_high, 4),
        })
    return pd.DataFrame(results)


def print_results(df: pd.DataFrame, title: str = "Momentum Analysis Results") -> None:
    """Pretty-print the analysis results."""
    try:
        from tabulate import tabulate
        print(f"\n{'='*70}")
        print(f"  {title}")
        print(f"{'='*70}")
        # Use 'simple' format — ASCII only, works on all terminals
        print(tabulate(df, headers="keys", tablefmt="simple",
                       floatfmt=".4f", showindex=False))
    except ImportError:
        print(df.to_string(index=False))


def save_results(df: pd.DataFrame, path: str | Path, label: str = "results") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path.with_suffix(".csv"), index=False)
    df.to_json(path.with_suffix(".json"), orient="records", indent=2)
    print(f"  Saved {label} -> {path.with_suffix('.csv')} / .json")


def find_best_signals(results_df: pd.DataFrame, min_accuracy: float = 0.55) -> pd.DataFrame:
    """
    Filter results to the statistically strongest signals:
      - accuracy >= min_accuracy
      - ci_low >= 0.50  (even the pessimistic CI bound beats coin flip)
    Sorted by edge_at_60 descending.
    """
    if results_df.empty or "accuracy" not in results_df.columns:
        return pd.DataFrame()
    strong = results_df[
        (results_df["accuracy"] >= min_accuracy) &
        (results_df["ci_low"] >= 0.50)
    ].sort_values("edge_at_60", ascending=False)
    return strong


if __name__ == "__main__":
    # Quick smoke-test with synthetic data
    rng = np.random.default_rng(42)
    n = 10_000
    fake = pd.DataFrame({
        "session_open":    rng.uniform(90_000, 100_000, n),
        "move_up_1m":      rng.exponential(40, n),
        "move_down_1m":    rng.exponential(40, n),
        "net_move_1m":     rng.normal(0, 50, n),
        "session_up":      rng.random(n) > 0.5,
    })
    thresholds = [10, 25, 50, 75, 100, 150, 200]
    results = analyze_thresholds(fake, thresholds, min_samples=30)
    print_results(results)
