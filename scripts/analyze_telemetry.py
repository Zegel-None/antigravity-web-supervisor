# -*- coding: utf-8 -*-
"""Analyze ~/mcp-superassistant/tool-telemetry.jsonl for MCP bottlenecks."""

from __future__ import annotations

import collections
import json
import os
import statistics
import sys
from pathlib import Path

_BASE_DIR = Path((os.environ.get("MCP_SUPERASSISTANT_DIR") or "").strip()).expanduser() if (os.environ.get("MCP_SUPERASSISTANT_DIR") or "").strip() else (Path(os.path.expanduser("~")) / "mcp-superassistant")
TELEMETRY_PATH = _BASE_DIR / "tool-telemetry.jsonl"


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else TELEMETRY_PATH
    if not path.exists():
        print(f"No telemetry file yet at: {path}")
        return

    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not rows:
        print(f"Telemetry file is empty: {path}")
        return

    by_tool: dict[str, list[dict]] = collections.defaultdict(list)
    errors: list[dict] = []
    rereads: collections.Counter[str] = collections.Counter()
    stalls: list[dict] = []
    large_shells: list[dict] = []
    obs_waits: collections.Counter[str] = collections.Counter()

    for r in rows:
        t = str(r.get("tool") or "unknown")
        by_tool[t].append(r)
        if r.get("status") != "ok":
            errors.append(r)
        if t == "read_files":
            for p in r.get("target_paths") or []:
                rereads[p] += 1
        if t == "run_shell" and int(r.get("cmd_len") or 0) >= 10000:
            large_shells.append(r)
        if t == "observe_jobs":
            obs_waits[str(r.get("wait_secs"))] += 1
        gap = r.get("gap_since_prev_ms")
        if isinstance(gap, int) and 90_000 <= gap <= 1_800_000:
            stalls.append(r)

    print(f"=== MCP Tool Telemetry Report ({len(rows)} calls, {rows[0].get('ts')} .. {rows[-1].get('ts')}) ===")
    print("\n[1] Tool Breakdown (calls | err% | p50ms | maxms | avg_resp_B | imgs):")
    for t, items in sorted(by_tool.items(), key=lambda kv: len(kv[1]), reverse=True):
        durs = [int(x.get("duration_ms") or 0) for x in items]
        err_cnt = sum(1 for x in items if x.get("status") != "ok")
        avg_txt = int(statistics.mean(int(x.get("resp_text_bytes") or 0) for x in items))
        img_cnt = sum(int(x.get("resp_image_count") or 0) for x in items)
        p50 = int(statistics.median(durs)) if durs else 0
        mx = max(durs) if durs else 0
        print(f"  - {t:24s} calls={len(items):3d} err={err_cnt:2d} ({100*err_cnt/len(items):4.1f}%) p50={p50:5d}ms max={mx:6d}ms resp={avg_txt:6d}B imgs={img_cnt}")

    if errors:
        print(f"\n[2] Recent Errors ({len(errors)} total, last 10):")
        for e in errors[-10:]:
            print(f"  - [{e.get('ts')}] {e.get('tool')} ({e.get('status')} code={e.get('rpc_error_code')}): {e.get('error_summary')}")

    hot_files = [(p, c) for p, c in rereads.most_common(8) if c >= 3]
    if hot_files:
        print("\n[3] Re-read Hotspot Files (>=3 reads):")
        for p, c in hot_files:
            print(f"  - {c:3d}x {p}")

    if large_shells:
        print(f"\n[4] Oversized run_shell Scripts (>=10KB): {len(large_shells)} calls (max={max(int(x.get('cmd_len') or 0) for x in large_shells)} chars)")

    if obs_waits:
        print(f"\n[5] observe_jobs wait_secs distribution: {dict(obs_waits)}")

    if stalls:
        print(f"\n[6] Suspected Model/User Stall Gaps (90s..30m between calls): {len(stalls)}")
        for s in stalls[-8:]:
            print(f"  - [{s.get('ts')}] gap={int(s['gap_since_prev_ms']/1000)}s before {s.get('tool')}")


if __name__ == "__main__":
    main()
