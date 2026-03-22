"""
Polymarket Resolution Verifier
==============================
Back-fills and corrects resolution data in trade log CSVs using the
Polymarket Gamma API as the authoritative source.

For each logged trade:
  1. Derives the market slug from the trade timestamp
     (floor to nearest 5-min boundary → {prefix}-updown-5m-{unix_open_ts})
  2. Fetches the Gamma API event for that slug
  3. Determines which outcome resolved (outcomePrices: "1" = winner)
  4. Corrects resolved_up and won in the CSV if they don't match
  5. Appends three new columns if not already present:
       poly_resolved_up   — what Polymarket says resolved (True/False)
       poly_final_price   — eventMetadata.finalPrice (closing price used for settlement)
       poly_price_to_beat — eventMetadata.priceToBeat (opening price threshold)

Usage:
    python scripts/verify_resolutions.py                  # all logs/trades_*.csv
    python scripts/verify_resolutions.py --log logs/trades_eth.csv
    python scripts/verify_resolutions.py --all --dry-run  # preview only
"""

import argparse
import csv
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import requests

GAMMA_API = "https://gamma-api.polymarket.com"

# Map base asset name → Polymarket slug prefix
# For _2m variants the same markets are traded, just with a wider signal window
SLUG_PREFIX_MAP = {
    "btc":  "btc-updown-5m",
    "eth":  "eth-updown-5m",
    "sol":  "sol-updown-5m",
    "xrp":  "xrp-updown-5m",
    "doge": "doge-updown-5m",
    "bnb":  "bnb-updown-5m",
    "hype": "hype-updown-5m",
}

RATE_LIMIT_SLEEP = 0.35   # seconds between Gamma API calls


# ── Helpers ───────────────────────────────────────────────────────────────────

def log_path_to_slug_prefix(log_path: Path) -> str:
    """
    Derive the Polymarket slug prefix from the trade log filename.
    trades_eth_2m.csv → "eth_2m" → base "eth" → "eth-updown-5m"
    """
    stem = log_path.stem.removeprefix("trades_")   # e.g. "eth_2m" or "btc"
    base = stem.removesuffix("_2m")                # strip 2m variant suffix
    prefix = SLUG_PREFIX_MAP.get(base)
    if not prefix:
        raise ValueError(
            f"Unknown asset '{base}' from {log_path.name}. "
            f"Add it to SLUG_PREFIX_MAP."
        )
    return prefix


def candle_open_ts(trade_timestamp: str) -> int:
    """
    Return the Unix timestamp of the candle open for a given trade timestamp.
    The trade is placed during the signal window (first 1-2 min of the candle),
    so flooring to the nearest 5-min boundary gives the candle open time.
    """
    dt = datetime.fromisoformat(trade_timestamp)
    unix = int(dt.timestamp())
    return unix - (unix % 300)


def fetch_event(slug: str) -> dict | None:
    """Fetch the raw Gamma API event dict for a given slug. Returns None on failure."""
    try:
        resp = requests.get(f"{GAMMA_API}/events", params={"slug": slug}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        events = data if isinstance(data, list) else data.get("events", [])
        return events[0] if events else None
    except Exception:
        return None


def parse_resolution(event: dict) -> tuple:
    """
    Extract resolution data from a Gamma API event.

    Returns:
        resolved_up     (bool | None)  — True=UP won, False=DOWN won, None=unsettled
        poly_final_price     (float | None) — eventMetadata.finalPrice
        poly_price_to_beat   (float | None) — eventMetadata.priceToBeat
    """
    markets = event.get("markets", [{}])
    m = markets[0] if markets else {}

    # ── Outcome resolution ──────────────────────────────────────────────────
    resolved_up = None
    outcome_prices_raw = m.get("outcomePrices")
    outcomes_raw       = m.get("outcomes", '["Yes", "No"]')

    if outcome_prices_raw and len(outcome_prices_raw) >= 2:
        try:
            outcomes = (
                json.loads(outcomes_raw)
                if isinstance(outcomes_raw, str)
                else outcomes_raw
            )
            # outcomePrices may be a JSON-encoded string (same pattern as outcomes)
            outcome_prices_list = (
                json.loads(outcome_prices_raw)
                if isinstance(outcome_prices_raw, str)
                else outcome_prices_raw
            )
            prices = [float(p) for p in outcome_prices_list]

            # Locate the "UP" outcome: markets use either "Yes"/"No" (BTC)
            # or "Up"/"Down" (ETH, SOL, XRP, DOGE, BNB, …)
            up_idx = 0
            for i, outcome in enumerate(outcomes):
                if str(outcome).lower() in ("yes", "up"):
                    up_idx = i
                    break

            up_price = prices[up_idx]
            if up_price >= 0.99:
                resolved_up = True
            elif up_price <= 0.01:
                resolved_up = False
            # else: market not yet settled → leave as None
        except Exception:
            pass

    # ── eventMetadata prices ────────────────────────────────────────────────
    meta = event.get("eventMetadata") or {}

    def _float(val):
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    poly_final_price   = _float(meta.get("finalPrice"))
    poly_price_to_beat = _float(meta.get("priceToBeat"))

    return resolved_up, poly_final_price, poly_price_to_beat


def _to_bool(val) -> bool | None:
    """Normalize CSV-read booleans (True/False strings, actual bools, NaN → None)."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, float) and val != val:   # NaN
        return None
    s = str(val).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    return None


# ── CSV reader that tolerates trailing commas ─────────────────────────────────

def _read_csv_safe(path: Path) -> tuple:
    """
    Read a CSV, tolerating trailing commas on data rows (a known issue in older
    trade logs where the writer appended an extra delimiter).

    Returns (fieldnames: list[str], rows: list[dict])
    """
    raw = path.read_text(encoding="utf-8")
    reader = csv.DictReader(io.StringIO(raw))
    fieldnames = reader.fieldnames or []
    n_cols = len(fieldnames)
    rows = []
    for row in reader:
        # DictReader with trailing commas creates a None key; drop it.
        row.pop(None, None)
        # Truncate any extra keys to the expected column count
        trimmed = {k: v for k, v in list(row.items())[:n_cols]}
        rows.append(trimmed)
    return fieldnames, rows


def _write_csv_safe(path: Path, fieldnames: list, rows: list) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ── Main verifier ─────────────────────────────────────────────────────────────

def verify_log(log_path: Path, dry_run: bool, verbose: bool) -> dict:
    print(f"\n{'='*60}")
    print(f"  {log_path.name}")
    print(f"{'='*60}")

    try:
        slug_prefix = log_path_to_slug_prefix(log_path)
    except ValueError as e:
        print(f"  SKIP: {e}")
        return {}

    try:
        fieldnames, rows = _read_csv_safe(log_path)
    except Exception as e:
        print(f"  ERROR reading file: {e}")
        return {}

    if not rows:
        print("  Empty — skipping.")
        return {}

    # Ensure new columns exist in fieldnames (append at end if missing)
    new_cols = ["poly_resolved_up", "poly_final_price", "poly_price_to_beat"]
    for col in new_cols:
        if col not in fieldnames:
            fieldnames.append(col)
            for row in rows:
                row.setdefault(col, "")

    stats = {"correct": 0, "fixed": 0, "unresolved": 0, "not_found": 0, "error": 0}

    for i, row in enumerate(rows):
        line_no = i + 2  # +1 for header row, +1 for 1-based file line numbers
        ts_str = row.get("timestamp", "")
        if not ts_str:
            stats["error"] += 1
            continue

        try:
            open_ts = candle_open_ts(ts_str)
        except Exception:
            if verbose:
                print(f"  [L{line_no:<4}] Bad timestamp: {ts_str!r}")
            stats["error"] += 1
            continue

        slug = f"{slug_prefix}-{open_ts}"

        event = fetch_event(slug)
        time.sleep(RATE_LIMIT_SLEEP)

        if event is None:
            if verbose:
                print(f"  [L{line_no:<4}] {slug} — not found in Gamma API")
            stats["not_found"] += 1
            continue

        api_resolved_up, final_price, price_to_beat = parse_resolution(event)

        # Always write poly metadata regardless of resolution status
        if final_price is not None:
            row["poly_final_price"] = final_price
        if price_to_beat is not None:
            row["poly_price_to_beat"] = price_to_beat
        if api_resolved_up is not None:
            row["poly_resolved_up"] = api_resolved_up

        if api_resolved_up is None:
            if verbose:
                print(f"  [L{line_no:<4}] {slug} — not yet settled")
            stats["unresolved"] += 1
            continue

        # Compare with logged values
        logged_resolved_up = _to_bool(row.get("resolved_up"))
        logged_won         = _to_bool(row.get("won"))
        direction          = str(row.get("direction", "")).upper().strip()
        expected_won       = (
            (direction == "UP"   and     api_resolved_up) or
            (direction == "DOWN" and not api_resolved_up)
        )

        if logged_resolved_up == api_resolved_up and logged_won == expected_won:
            stats["correct"] += 1
        else:
            label = f"{slug}"
            print(
                f"  [L{line_no:<4}] {label}\n"
                f"          resolved_up: {logged_resolved_up!s:>5} → {api_resolved_up!s:<5}   "
                f"won: {logged_won!s:>5} → {expected_won!s}"
            )
            row["resolved_up"] = str(api_resolved_up)
            row["won"]         = str(expected_won)
            stats["fixed"] += 1

    # Summary
    total = len(rows)
    print(
        f"\n  {total} trades total\n"
        f"  {stats['correct']:>4} already correct\n"
        f"  {stats['fixed']:>4} fixed\n"
        f"  {stats['unresolved']:>4} not yet settled\n"
        f"  {stats['not_found']:>4} slug not found in API\n"
        f"  {stats['error']:>4} errors (bad timestamp / unreadable row)"
    )

    if not dry_run:
        _write_csv_safe(log_path, fieldnames, rows)
        print(f"  Saved → {log_path}")
    else:
        print("  DRY RUN — no file written")

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify and correct Polymarket resolutions in trade log CSVs"
    )
    parser.add_argument(
        "--log", default=None,
        help="Path to a single trade log CSV (default: all logs/trades_*.csv)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would change without writing files"
    )
    parser.add_argument(
        "--verbose", action="store_true",
        help="Print every slug looked up, including correct and unresolved rows"
    )
    parser.add_argument(
        "--debug-slug", default=None, metavar="SLUG",
        help="Print raw Gamma API response for one slug and exit (e.g. eth-updown-5m-1742425200)"
    )
    args = parser.parse_args()

    if args.debug_slug:
        event = fetch_event(args.debug_slug)
        if event is None:
            print(f"No event found for slug: {args.debug_slug}")
        else:
            import pprint
            print(f"\nRaw event for {args.debug_slug}:")
            pprint.pprint(event, depth=4)
            resolved_up, final_price, price_to_beat = parse_resolution(event)
            print(f"\nParsed: resolved_up={resolved_up}, final_price={final_price}, price_to_beat={price_to_beat}")
        return

    if args.log:
        paths = [Path(args.log)]
    else:
        paths = sorted(Path("logs").glob("trades_*.csv"))

    if not paths:
        print("No trade log files found in logs/.")
        sys.exit(1)

    totals = {"correct": 0, "fixed": 0, "unresolved": 0, "not_found": 0, "error": 0}
    for p in paths:
        result = verify_log(p, dry_run=args.dry_run, verbose=args.verbose)
        for k in totals:
            totals[k] += result.get(k, 0)

    if len(paths) > 1:
        print(f"\n{'='*60}")
        print(f"  ALL FILES TOTAL")
        print(f"{'='*60}")
        for k, v in totals.items():
            print(f"  {k:>12}: {v}")

    print("\nDone.")


if __name__ == "__main__":
    main()
