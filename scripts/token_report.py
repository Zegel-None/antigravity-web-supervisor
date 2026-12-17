#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Instant zero-dependency CLI dashboard for ~/mcp-superassistant/token-ledger.jsonl.

Examples:
  python scripts/token_report.py
  python scripts/token_report.py --since-min 60
  python scripts/token_report.py --since 2026-12-17T14:00:00Z --tab 1069054338
  python scripts/token_report.py --recent 25 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "mcp"))

import token_ledger  # noqa: E402


def _fmt_k(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect live per-turn & per-tool token consumption ledger.")
    ap.add_argument("--ledger", type=str, default="", help="Override token-ledger.jsonl path.")
    ap.add_argument("--since", type=str, default="", help="UTC ISO cutoff (e.g. 2026-12-17T14:00:00Z).")
    ap.add_argument("--since-min", type=float, default=None, help="Rolling window in minutes (e.g. 60).")
    ap.add_argument("--tab", type=int, default=None, help="Filter model turns to one Edge tabId.")
    ap.add_argument("--recent", type=int, default=15, help="Number of recent model turns to display.")
    ap.add_argument("--json", action="store_true", help="Emit raw JSON summary.")
    args = ap.parse_args()

    lp = Path(args.ledger).expanduser() if args.ledger else None
    stats = token_ledger.summarize_ledger(
        ledger_path=lp,
        since_ts=args.since,
        since_min=args.since_min,
        tab_id=args.tab,
        recent=args.recent,
    )
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    tot = stats["totals"]
    print(f"=== Token Consumption Ledger ({stats['ledgerPath']}) ===")
    if stats["since"]:
        print(f"Window: ts >= {stats['since']}")
    print(
        f"Model Turns : {tot['model_turns']} (exact={tot['exact_turns']}, est={tot['estimated_turns']})"
        f" | Est. Cost: ${tot['estimated_usd']:.4f}"
    )
    print(
        f"Input Tokens: total={_fmt_k(tot['total_prompt_tokens'])}"
        f" (uncached={_fmt_k(tot['uncached_input_tokens'])}, cached={_fmt_k(tot['cached_input_tokens'])},"
        f" cache_hit={tot['cache_hit_rate'] * 100:.1f}%)"
    )
    print(
        f"Output Toks : total={_fmt_k(tot['output_tokens'])}"
        f" (thoughts={_fmt_k(tot['thoughts_tokens'])}, reply={_fmt_k(tot['reply_tokens'])})"
    )
    print(
        f"Tool Calls  : {tot['tool_calls']} (errs={tot['tool_errors']})"
        f" | arg_out~={_fmt_k(tot['tool_arg_tokens_est'])}"
        f" | resp_in~={_fmt_k(tot['tool_resp_tokens_est'])}"
        f" | dedup_saved={tot['dedup_hits']}x (~{_fmt_k(tot['dedup_saved_tokens_est'])})"
    )

    if stats["byModel"]:
        print("\n--- By Model ---")
        for m, v in stats["byModel"].items():
            print(
                f"  {m:28s} turns={v['turns']:3d} uncached={_fmt_k(v['uncached_input']):>7s}"
                f" cached={_fmt_k(v['cached_input']):>7s} out={_fmt_k(v['output']):>7s}"
                f" (think={_fmt_k(v['thoughts']):>6s}) usd=${v['estimated_usd']:.4f}"
            )

    if stats["byTool"]:
        print("\n--- By Tool (Est. Token Footprint) ---")
        for tname, v in list(stats["byTool"].items())[:12]:
            print(
                f"  {tname:22s} calls={v['calls']:3d} errs={v['errors']:2d}"
                f" arg_out~={_fmt_k(v['arg_tokens_est']):>7s}"
                f" resp_in~={_fmt_k(v['resp_tokens_est']):>7s}"
                f" saved~={_fmt_k(v['dedup_saved_tokens_est']):>6s}"
            )

    if stats["recentTurns"]:
        print(f"\n--- Recent {len(stats['recentTurns'])} Model Turns ---")
        for rt in stats["recentTurns"]:
            tag = "EXACT" if rt["exact"] else "EST  "
            usd_s = f"${rt['usd']:.4f}" if isinstance(rt["usd"], (int, float)) else "  n/a "
            print(
                f"  {rt['ts']} [{tag}] tab={rt['tab_id']} {str(rt['model'] or '?'):22s}"
                f" in={_fmt_k(rt['uncached_in']):>6s}+{ _fmt_k(rt['cached_in']):>6s}c({rt['cache_hit']*100:4.0f}%)"
                f" out={_fmt_k(rt['output']):>6s}(th={_fmt_k(rt['thoughts']):>5s})"
                f" {rt['duration_ms']:>6d}ms {usd_s}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
