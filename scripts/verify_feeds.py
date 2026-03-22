#!/usr/bin/env python3
"""
verify_feeds.py — confirm every configured Chainlink feed is reading the correct pair.

Usage:
    python scripts/verify_feeds.py                  # checks all configs/*.yaml
    python scripts/verify_feeds.py configs/eth.yaml  # checks one config
"""
import sys
from pathlib import Path

# Ensure project root is on sys.path so `src` is importable regardless of
# which directory the script is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml
from src.data.chainlink_feed import ChainlinkFeed

CONFIG_DIR = Path("configs")

def check(config_path: Path) -> bool:
    cfg = yaml.safe_load(config_path.read_text())
    asset       = cfg.get("asset", {}).get("display_name", config_path.stem.upper())
    feed_addr   = cfg.get("chainlink", {}).get("feed_address", "")
    rpc_url     = cfg.get("chainlink", {}).get("rpc_url", "https://polygon-bor-rpc.publicnode.com")

    if not feed_addr:
        print(f"  [{asset}]  ❌  No feed_address in config")
        return False

    try:
        feed = ChainlinkFeed(rpc_url=rpc_url, feed_address=feed_addr)
        desc     = feed.description()
        decimals = feed.decimals
        pt       = feed.latest()
        print(f"  [{asset}]  feed={feed_addr}")
        print(f"           description = \"{desc}\"")
        print(f"           decimals    = {decimals}")
        print(f"           latest      = {pt.price:,.6f}  (round {pt.round_id}, updated {pt.updated_at})")
        ok = asset.upper() in desc.upper() or any(
            tok in desc.upper() for tok in asset.upper().split("/")
        )
        if not ok:
            print(f"           ⚠️  WARNING: asset name '{asset}' not found in description '{desc}'")
        else:
            print(f"           ✅  description looks correct")
        return ok
    except Exception as exc:
        print(f"  [{asset}]  ❌  ERROR: {exc}")
        return False

def main():
    paths = [Path(p) for p in sys.argv[1:]] if len(sys.argv) > 1 else sorted(CONFIG_DIR.glob("*.yaml"))
    print(f"\nVerifying {len(paths)} Chainlink feed(s)...\n")
    results = {p.stem: check(p) for p in paths}
    print()
    ok  = [k for k, v in results.items() if v]
    bad = [k for k, v in results.items() if not v]
    if ok:  print(f"✅  Passed: {', '.join(ok)}")
    if bad: print(f"❌  Failed: {', '.join(bad)}")
    if bad: sys.exit(1)

if __name__ == "__main__":
    main()
