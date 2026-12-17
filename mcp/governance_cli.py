# -*- coding: utf-8 -*-
"""CLI for deterministic plan contract governance (init, probe, verify, CR, rebut, KPI)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import governance_guard as gguard  # noqa: E402
import governance_probe as gprobe  # noqa: E402
import governance_store as gs  # noqa: E402
import governance_verifier as gver  # noqa: E402
import mode_state  # noqa: E402


def _resolve_mission_id(explicit: str | None) -> str:
    if explicit and explicit.strip():
        return mode_state.sanitize_mission_id(explicit.strip())
    mstate = mode_state.load_mode_state()
    mid = str(mstate.get("missionId") or "").strip()
    if not mid:
        raise ValueError("missionId is required (pass --mission-id or bind missionId via mode_state)")
    return mid


def _print_json(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic plan-contract governance CLI.")
    parser.add_argument("--mission-id", default=None, help="Mission ID (defaults to bound missionId in supervisor-mode.json).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize and lock a mission contract JSON.")
    p_init.add_argument("--contract", required=True, help="Path to mission contract JSON file.")
    p_init.add_argument("--allow-dirty-protected", action="store_true", help="Explicitly allow dirty git-tracked protected files (logged as exception).")
    p_init.add_argument("--overwrite", action="store_true", help="Overwrite an existing locked mission.")
    p_init.add_argument("--bind", action="store_true", help="Also bind missionId in supervisor-mode.json.")

    p_val = sub.add_parser("validate-draft", help="Lint an LLM-generated Stage-1 contract.json draft before locking.")
    p_val.add_argument("--contract", required=True, help="Path to draft contract JSON.")

    p_dp = sub.add_parser("draft-prompt", help="Print Stage-1 -> Stage-2 prompt for Gemini Web to emit contract.json.")
    p_dp.add_argument("--project", required=True, help="Project name.")
    p_dp.add_argument("--worktree", required=True, help="Worktree path.")
    p_dp.add_argument("--branch", default="", help="Allowed feature branch name.")
    p_dp.add_argument("--extra-repo", action="append", default=[], help="Repeatable key=path for cross-repo verification targets.")

    sub.add_parser("install-hooks", help="Install non-destructive git pre-push guard hook in worktree.")
    sub.add_parser("uninstall-hooks", help="Remove governance git pre-push guard hook block.")
    sub.add_parser("anchor", help="Print compact Governance Anchor for session injection.")

    p_rlk = sub.add_parser("relock-protected", help="Re-hash and re-lock a protected asset after an approved Tier-2 edit.")
    p_rlk.add_argument("--asset-id", required=True, help="Protected asset ID (e.g. PA-EVAL-RUNNER).")

    p_cw = sub.add_parser("check-write", help="0ms pre-write guard check for a target file path.")
    p_cw.add_argument("--path", required=True, help="Target file path to check.")

    sub.add_parser("status", help="Print compact Audit Packet and status path.")

    p_probe = sub.add_parser("probe", help="Run a single 0-token drift & tamper probe.")
    p_probe.add_argument("--shadow", action="store_true", help="Shadow mode: record only, wakeHost=false.")

    p_ver = sub.add_parser("verify", help="Run independent verifier across items & hard red lines.")
    p_ver.add_argument("--items", default="", help="Optional comma-separated item IDs to verify.")
    p_ver.add_argument("--partial", action="store_true", help="Verify selected items only without enforcing final full gate.")

    p_chk = sub.add_parser("run-check", help="Run a single acceptance check or wrapped_runner check and emit E3 receipt.")
    p_chk.add_argument("--check-id", required=True, help="Check or hardRedLine ID.")

    p_claim = sub.add_parser("claim-done", help="Mark items SELF_REPORTED_DONE (E0).")
    p_claim.add_argument("--items", required=True, help="Comma-separated item IDs.")
    p_claim.add_argument("--note", default="", help="Optional note.")

    p_cr = sub.add_parser("submit-cr", help="Submit a Tier-1 or Tier-2 Change Request.")
    p_cr.add_argument("--tier", type=int, choices=[1, 2], required=True)
    p_cr.add_argument("--target-id", required=True)
    p_cr.add_argument("--change-type", required=True)
    p_cr.add_argument("--reason", required=True)
    p_cr.add_argument("--patch-json", default="{}", help="JSON object describing patch.")
    p_cr.add_argument("--gate-impact", choices=["none", "strengthened", "relaxed"], default="none")

    p_app = sub.add_parser("approve-cr", help="Approve or reject a CR (user required for gate relaxations).")
    p_app.add_argument("--cr-id", required=True)
    p_app.add_argument("--decision", choices=["approve", "reject"], required=True)
    p_app.add_argument("--actor", choices=["host", "user"], default="host")
    p_app.add_argument("--note", default="")

    p_reb = sub.add_parser("rebut", help="Submit a bounded timebox rebuttal for a non-CRITICAL alert.")
    p_reb.add_argument("--fp", required=True, help="Alert fingerprint.")
    p_reb.add_argument("--reason", required=True)
    p_reb.add_argument("--timebox-min", type=int, default=20)
    p_reb.add_argument("--exit-cond", default="")

    sub.add_parser("render-status", help="Re-render STATUS.md inside governance dir.")
    sub.add_parser("kpi-report", help="Print KPI report and mandatory exemption disclosure.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "init":
            res = gs.init_mission(
                args.contract,
                allow_dirty_protected=args.allow_dirty_protected,
                overwrite=args.overwrite,
                actor="host:cli",
            )
            if args.bind and res.get("ok"):
                mode_state.update_mode_state(mission_id=res["missionId"], updated_by="governance_cli")
                res["boundInModeState"] = True
            _print_json(res)
            return 0
        if args.cmd == "validate-draft":
            res = gs.lint_contract_draft(args.contract)
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "draft-prompt":
            extra: dict[str, str] = {}
            for item in args.extra_repo or []:
                if "=" in item:
                    k, v = item.split("=", 1)
                    if k.strip() and v.strip():
                        extra[k.strip()] = v.strip()
            prompt = gs.generate_stage1_contract_prompt(
                args.project,
                args.worktree,
                allowed_branch=args.branch,
                extra_repos=extra or None,
            )
            print(prompt)
            return 0
        if args.cmd == "check-write":
            res = gguard.check_write_allowed(args.path, mission_id=args.mission_id)
            _print_json(res)
            return 0 if res.get("allowed") else 2

        mid = _resolve_mission_id(args.mission_id)

        if args.cmd == "install-hooks":
            res = gguard.install_git_guard_hooks(mid)
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "uninstall-hooks":
            res = gguard.uninstall_git_guard_hooks(mid)
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "anchor":
            print(gs.build_governance_anchor(mid))
            return 0
        if args.cmd == "relock-protected":
            res = gs.relock_protected_asset(mid, args.asset_id, actor="host:cli")
            _print_json(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "status":
            _print_json({"ok": True, "auditPacket": gs.build_audit_packet(mid)})
            return 0
        if args.cmd == "probe":
            res = gprobe.run_probe(mid, shadow=args.shadow)
            _print_json(res)
            return 2 if res.get("wakeHost") else 0
        if args.cmd == "verify":
            items = [x.strip() for x in args.items.split(",") if x.strip()] or None
            res = gver.verify_mission(mid, item_ids=items, enforce_full_gate=not args.partial)
            _print_json(res)
            return 0 if res.get("passed") else 2
        if args.cmd == "run-check":
            res = gver.run_check(mid, args.check_id)
            _print_json(res)
            return 0 if res.get("ok") and res.get("receipt", {}).get("passed") else 2
        if args.cmd == "claim-done":
            items = [x.strip() for x in args.items.split(",") if x.strip()]
            res = gs.claim_done(mid, items, note=args.note, actor="host:cli")
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "submit-cr":
            patch = json.loads(args.patch_json)
            res = gs.submit_cr(
                mid,
                tier=args.tier,
                target_id=args.target_id,
                change_type=args.change_type,
                reason=args.reason,
                patch=patch,
                gate_impact=args.gate_impact,
                actor="host:cli",
            )
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "approve-cr":
            res = gs.approve_cr(mid, args.cr_id, decision=args.decision, actor=args.actor, note=args.note)
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "rebut":
            res = gs.rebut_alert(
                mid,
                fingerprint=args.fp,
                reason=args.reason,
                timebox_min=args.timebox_min,
                exit_cond=args.exit_cond,
                actor="host:cli",
            )
            _print_json(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "render-status":
            p = gs.render_status_markdown(mid)
            _print_json({"ok": True, "statusPath": str(p)})
            return 0
        if args.cmd == "kpi-report":
            _print_json(gs.build_kpi_report(mid))
            return 0
    except Exception as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
