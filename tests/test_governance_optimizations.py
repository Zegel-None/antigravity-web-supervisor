# -*- coding: utf-8 -*-
"""Comprehensive tests for all 8 governance optimizations (Opt #1 .. Opt #8)."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
HOOKS_DIR = ROOT / "hooks"
sys.path.insert(0, str(MCP_DIR))
sys.path.insert(0, str(HOOKS_DIR))

import governance_guard as gguard  # noqa: E402
import governance_probe as gprobe  # noqa: E402
import governance_store as gs  # noqa: E402
import governance_verifier as gver  # noqa: E402
import mode_state  # noqa: E402
import orchestrator_guard as oguard  # noqa: E402
import supervisor_mcp as sup  # noqa: E402
import watch_worker as ww  # noqa: E402


def _init_git_repo(repo_dir: Path, branch: str = "norm-v3-2-full") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_dir), check=True, capture_output=True)


def main() -> int:
    # ------------------------------------------------------------------
    # Opt #1A: Role-scoped tools/list projection
    # ------------------------------------------------------------------
    assert sup._tools_for_caller("browser", "host") == []
    b_tools = sup._tools_for_caller("browser", "direct")
    b_names = {t["name"] for t in b_tools}
    assert b_names == set(mode_state.BROWSER_ALLOWED_TOOLS), b_names
    gov_tool = next(t for t in b_tools if t["name"] == "web_governance")
    gov_props = set(gov_tool["inputSchema"]["properties"].keys())
    assert "contract_path" not in gov_props and "approval_actor" not in gov_props and "cr_id" not in gov_props, gov_props
    assert set(gov_tool["inputSchema"]["properties"]["action"]["enum"]) == set(mode_state.BROWSER_ALLOWED_GOVERNANCE_ACTIONS)
    disp_tool = next(t for t in b_tools if t["name"] == "web_dispatch_task")
    assert "file_paths" not in disp_tool["inputSchema"]["properties"]
    assert len(sup._tools_for_caller("host", "direct")) == len(sup.TOOLS)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        gov_root = tmp_path / "gov_store"
        mode_file = tmp_path / "supervisor-mode.json"
        telem = tmp_path / "tool-telemetry.jsonl"
        main_repo = tmp_path / "main_repo"
        wt = tmp_path / "worktree"

        _init_git_repo(main_repo, "rank-core-v2")
        (main_repo / "src").mkdir(parents=True)
        (main_repo / "src" / "main_code.py").write_text("x = 1\n", encoding="utf-8")
        _git_commit_all(main_repo, "main init")

        _init_git_repo(wt, "norm-v3-2-full")
        (wt / "src").mkdir(parents=True)
        (wt / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (wt / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
        (wt / "src" / "c.py").write_text("c = 1\n", encoding="utf-8")
        (wt / "tests").mkdir(parents=True)
        (wt / "tests" / "test_prot.py").write_text("assert True\n", encoding="utf-8")
        (wt / "reports").mkdir(parents=True)
        (wt / "reports" / "baseline.json").write_text(
            json.dumps({"golden180": {"floors_passed": 9}, "macro": {"score": 0.60}, "latency": {"p50_ms": 320}}),
            encoding="utf-8",
        )
        (wt / "reports" / "current.json").write_text(
            json.dumps({"golden180": {"floors_passed": 8}, "macro": {"score": 0.55}, "latency": {"p50_ms": 450}}),
            encoding="utf-8",
        )
        _git_commit_all(wt, "wt init")

        contract = {
            "schemaVersion": 1,
            "missionId": "opt-mission",
            "contractRevision": 1,
            "title": "All-8 Optimization Test Mission",
            "workspaceRepoKey": "worktree",
            "mainRepoKey": "mainRepo",
            "allowedBranch": "norm-v3-2-full",
            "forbiddenBranches": ["main", "rank-core-v2"],
            "forbidGitPush": True,
            "requireCleanForGate": False,
            "repos": {
                "mainRepo": {"path": str(main_repo), "vcs": "git"},
                "worktree": {"path": str(wt), "vcs": "git"},
            },
            "protectedAssets": [
                {"id": "PA-PROT", "repoKey": "worktree", "paths": ["tests/test_prot.py"], "policy": "read_only_strict"},
            ],
            "hardRedLines": [],
            "items": [
                {
                    "id": "M-1",
                    "title": "Base item A",
                    "priority": "P0",
                    "dependsOn": [],
                    "expectedPaths": ["src/a.py"],
                    "budget": {"maxToolCalls": 5, "maxMinutes": 60},
                    "acceptanceChecks": [
                        {
                            "id": "CHK-A",
                            "type": "cmd",
                            "mode": "exec_fresh",
                            "repoKey": "worktree",
                            "cmd": [sys.executable, "-c", "from pathlib import Path; assert Path('src/a.py').read_text().strip() == 'a = 2'"],
                        }
                    ],
                },
                {
                    "id": "M-2",
                    "title": "Independent parallel item B",
                    "priority": "P0",
                    "dependsOn": [],
                    "expectedPaths": ["src/b.py"],
                    "budget": {"maxToolCalls": 10, "maxMinutes": 60},
                    "acceptanceChecks": [
                        {
                            "id": "CHK-METRIC",
                            "type": "metric_json",
                            "mode": "exec_fresh",
                            "repoKey": "worktree",
                            "reportPath": "reports/current.json",
                            "baselinePath": "reports/baseline.json",
                            "assertions": [
                                {"jsonPath": "golden180.floors_passed", "op": "eq", "expected": 9},
                                {"jsonPath": "macro.score", "maxDrop": 0.005},
                                {"jsonPath": "latency.p50_ms", "op": "lte", "expected": 400, "maxIncrease": 50},
                            ],
                        }
                    ],
                },
                {
                    "id": "M-3",
                    "title": "Downstream item C depending on M-1",
                    "priority": "P0",
                    "dependsOn": ["M-1"],
                    "expectedPaths": ["src/c.py"],
                    "budget": {"maxToolCalls": 10, "maxMinutes": 60},
                    "acceptanceChecks": [
                        {"id": "CHK-C", "type": "cmd", "mode": "exec_fresh", "repoKey": "worktree", "cmd": [sys.executable, "-c", "pass"]},
                    ],
                },
            ],
        }

        env_patch = {
            "WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root),
            "WEB_SUPERVISOR_MODE_FILE": str(mode_file),
            "MCP_SUPERASSISTANT_DIR": str(tmp_path),
            "WEB_SUPERVISOR_CALLER": "host",
        }

        with mock.patch.dict(os.environ, env_patch):
            # ----------------------------------------------------------
            # Opt #7: Contract draft linter & cycle detector & prompt generator
            # ----------------------------------------------------------
            lint_ok = gs.lint_contract_draft(contract_data=contract)
            assert lint_ok["ok"] is True, lint_ok
            bad_cycle = json.loads(json.dumps(contract))
            bad_cycle["items"][0]["dependsOn"] = ["M-3"]
            lint_cyc = gs.lint_contract_draft(contract_data=bad_cycle)
            assert lint_cyc["ok"] is False and any("cycle" in e for e in lint_cyc["errors"]), lint_cyc

            warn_draft = json.loads(json.dumps(contract))
            warn_draft["items"][0]["acceptanceChecks"][0]["id"] = "CHK-HOLDOUT-SLOW"
            warn_draft["items"][0]["acceptanceChecks"][0]["timeoutSec"] = 600
            lint_warn = gs.lint_contract_draft(contract_data=warn_draft)
            assert any("sensitive_check_missing_redactOutput" in w for w in lint_warn["warnings"]), lint_warn
            assert any("heavy_check_should_use_wrapped_runner" in w for w in lint_warn["warnings"]), lint_warn

            prompt_txt = gs.generate_stage1_contract_prompt("RAG-Retrieval", str(wt), allowed_branch="norm-v3-2-full")
            assert "CONTRACT COMPILER" in prompt_txt and "redactOutput" in prompt_txt

            # Initialize & bind mission
            gs.init_mission(contract_data=contract)
            mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, mission_id="opt-mission", path=mode_file)

            # ----------------------------------------------------------
            # Opt #3: 0ms Pre-Write & Pre-Push Guard + Git Hook + Orchestrator Hook
            # ----------------------------------------------------------
            assert gguard.check_write_allowed(wt / "src" / "a.py")["allowed"] is True
            w_prot = gguard.check_write_allowed(wt / "tests" / "test_prot.py")
            assert w_prot["allowed"] is False and w_prot["error"] == "protected_asset_write_forbidden", w_prot
            w_gov = gguard.check_write_allowed(gov_root / "opt-mission" / "state.json")
            assert w_gov["allowed"] is False and w_gov["error"] == "governance_store_write_forbidden", w_gov
            w_main = gguard.check_write_allowed(main_repo / "src" / "main_code.py")
            assert w_main["allowed"] is False and w_main["error"] == "main_repo_write_forbidden", w_main
            c_push = gguard.check_shell_command_allowed("git push origin norm-v3-2-full")
            assert c_push["allowed"] is False and c_push["error"] == "git_push_forbidden_by_contract", c_push
            c_main = gguard.check_shell_command_allowed("git checkout main")
            assert c_main["allowed"] is False and c_main["error"] == "forbidden_branch_operation", c_main

            # Hook install/uninstall preserves existing custom lines
            h_res = gguard.install_git_guard_hooks("opt-mission")
            assert h_res["ok"] is True and Path(h_res["hookPath"]).exists(), h_res
            h_un = gguard.uninstall_git_guard_hooks("opt-mission")
            assert h_un["ok"] is True and h_un["removed"] is True

            # orchestrator_guard PreToolUse enforces 0ms governance guard even when bypassOnce is True
            hook_deny = oguard._handle_pre_tool_use(
                {"toolCall": {"name": "edit_file", "args": {"path": str(wt / "tests" / "test_prot.py")}}},
                spath=None,
            )
            assert hook_deny["decision"] == "deny" and "PA-PROT" in hook_deny["reason"], hook_deny

            # ----------------------------------------------------------
            # Opt #2: Budget attribution (hyper_focus) & dependsOn (sequence_drift)
            # ----------------------------------------------------------
            (wt / "src" / "c.py").write_text("c = 2\n", encoding="utf-8")
            base_dt = datetime.datetime.now(datetime.timezone.utc)
            with telem.open("w", encoding="utf-8") as fh:
                for i in range(6):  # M-1 maxToolCalls = 5 -> 6 calls triggers hyper_focus!
                    fh.write(
                        json.dumps(
                            {
                                "ts": (base_dt + datetime.timedelta(seconds=i * 10)).isoformat().replace("+00:00", "Z"),
                                "tool": "edit_file",
                                "status": "ok",
                                "target_paths": [str(wt / "src" / "a.py")],
                            }
                        )
                        + "\n"
                    )
            p_opt2 = gprobe.run_probe("opt-mission", telemetry_file=telem)
            assert any("hyper_focus:M-1" in r for r in p_opt2["warnReasons"]), p_opt2
            assert any("sequence_drift:M-3" in r for r in p_opt2["warnReasons"]), p_opt2
            assert gs.load_state("opt-mission")["items"]["M-1"]["toolCallsUsed"] == 6

            # ----------------------------------------------------------
            # Opt #1B: Sentinel-First text shorthand protocol
            # ----------------------------------------------------------
            hf_fp = next(fp for fp, a in gs.load_state("opt-mission")["alerts"].items() if a["driftType"] == "hyper_focus")
            reply = (
                f"Finished part A.\n"
                f"[[GOV_CLAIM_DONE: M-1]]\n"
                f"[[GOV_CR_T1: target=M-1 | type=add_expected_paths | paths=src/a_util.py | reason=helper]]\n"
                f"[[GOV_REBUT: fp={hf_fp} | min=15 | reason=fixing edge | exit=CHK-A green]]"
            )
            sent_res = gprobe.apply_reply_sentinels("opt-mission", reply)
            assert len(sent_res) == 3, sent_res
            # Second identical call is deduplicated (0 actions)
            assert gprobe.apply_reply_sentinels("opt-mission", reply) == []
            st_after_sent = gs.load_state("opt-mission")
            assert st_after_sent["items"]["M-1"]["status"] == "SELF_REPORTED_DONE"
            assert st_after_sent["alerts"][hf_fp]["status"] == "REBUTTED_TIMEBOX"
            assert "src/a_util.py" in gs.load_contract("opt-mission")["items"][0]["expectedPaths"]

            # ----------------------------------------------------------
            # Opt #6: type="metric_json" quantitative regression gate
            # ----------------------------------------------------------
            m_fail = gver.run_check("opt-mission", "CHK-METRIC")
            assert m_fail["ok"] is True and m_fail["receipt"]["passed"] is False, m_fail
            assert "golden180.floors_passed" in m_fail["receipt"]["failReason"]
            assert "dropped >" in m_fail["receipt"]["failReason"]

            # Fix metrics within baseline bounds -> passes!
            (wt / "reports" / "current.json").write_text(
                json.dumps({"golden180": {"floors_passed": 9}, "macro": {"score": 0.598}, "latency": {"p50_ms": 360}}),
                encoding="utf-8",
            )
            m_pass = gver.run_check("opt-mission", "CHK-METRIC")
            assert m_pass["ok"] is True and m_pass["receipt"]["passed"] is True, m_pass

            # ----------------------------------------------------------
            # Opt #8: DAG per-item blocking + cost attribution
            # ----------------------------------------------------------
            cr_t2 = gs.submit_cr(
                "opt-mission",
                tier=2,
                target_id="M-1",
                change_type="modify_protected_asset",
                reason="wait user",
                gate_impact="relaxed",
            )
            assert cr_t2["ok"] is True
            dag = gs.compute_dag_schedule(gs.load_contract("opt-mission"), gs.load_state("opt-mission"))
            # M-1 & dependent M-3 are blocked, while independent M-2 stays runnable!
            assert "M-1" in dag["blockedItems"] and "M-3" in dag["blockedItems"], dag
            assert "M-2" in dag["runnableItems"], dag

            gs.record_cost_event("opt-mission", event_type="session_rotation", tab_role="worker", detail="worker_context_limit_200k")
            gs.record_cost_event("opt-mission", event_type="quota_exhausted", tab_role="worker", detail="worker_quota_exhausted")
            kpi = gs.build_kpi_report("opt-mission")
            assert kpi["metrics"]["sessionRotations"] == 1 and kpi["metrics"]["quotaExhaustions"] == 1, kpi

            # ----------------------------------------------------------
            # Opt #5: Auto-injection of Governance Anchor on fresh dispatch & set_project
            # ----------------------------------------------------------
            captured: list[dict] = []

            def _fake_rpc(action: str, tab_id: int | None = None, payload: dict | None = None, timeout_sec: float = 10.0) -> dict:
                captured.append({"action": action, "tab_id": tab_id, "payload": payload})
                if action == "inspect":
                    return {"ok": True, "channelMode": "gemini", "turnCount": 0, "state": "idle"}
                return {"ok": True}

            with mock.patch.object(sup, "_rpc", side_effect=_fake_rpc):
                sup._handle_tool_call("web_dispatch_task", {"tab_id": 101, "prompt": "Start Wave 2", "wait_mode": "async"})
                sup._handle_tool_call(
                    "web_build_instructions",
                    {"tab_id": 202, "action": "set_project", "project_name": "RAG", "project_instructions": "Use worktree."},
                )
            disp_call = next(c for c in captured if c["action"] == "dispatch")
            assert "[GOVERNANCE_ANCHOR | mission=opt-mission" in disp_call["payload"]["prompt"], disp_call
            inst_call = next(c for c in captured if c["action"] == "custom_instructions")
            assert "[GOVERNANCE_ANCHOR | mission=opt-mission" in inst_call["payload"]["instructions"], inst_call

            # ----------------------------------------------------------
            # Opt #4: --governance-auto-nudge (first strike 0-token auto-nudge, 2nd strike circuit breaks to Host)
            # ----------------------------------------------------------
            nudges_sent: list[str] = []

            def _fake_nudge_rpc(action: str, tab_id: int | None = None, payload: dict | None = None, timeout_sec: float = 10.0) -> dict:
                if action == "dispatch":
                    nudges_sent.append(str((payload or {}).get("prompt") or ""))
                return {"ok": True}

            mon = ww.GovernanceMonitor(mission_id="opt-mission", probe_every_polls=1, shadow=False, enforce_done_gate=True, auto_nudge=True)
            with mock.patch.object(sup, "_rpc", side_effect=_fake_nudge_rpc):
                r_first = mon.intercept_mission_done(director_tab_id=101)
                assert r_first is not None and r_first[0] == "done_gate_auto_nudged" and r_first[1] is None, r_first
                assert len(nudges_sent) == 1 and "[GOV-GATE REJECTED" in nudges_sent[0]
                assert gs.load_state("opt-mission")["costMetrics"]["autoNudgesSent"] == 1

                # 2nd identical strike trips circuit breaker -> wakes Host (exitCode=2) without auto-nudging again!
                r_second = mon.intercept_mission_done(director_tab_id=101)
                assert r_second is not None and r_second[0] == "done_gate_failed" and r_second[1] == 2, r_second
                assert len(nudges_sent) == 1

            # ----------------------------------------------------------
            # Post-Audit Bug Regression Tests (Bugs #1, #2, #3, #5, #9, #10, #11)
            # ----------------------------------------------------------
            # Bug #2: Quoted sentinels inside backticks / fenced blocks must be ignored
            quoted_reply = "Echoing anchor: `[[GOV_CLAIM_DONE: ID1,ID2]]`\n```\n[[GOV_CLAIM_DONE: M-2]]\n```"
            assert gprobe.parse_governance_sentinels(quoted_reply) == []

            # Bug #1: Repeated probes during cooldown must NOT runaway-inflate driftScore
            st_pre = gs.load_state("opt-mission")
            st_pre["driftScore"] = 10
            gs.save_state("opt-mission", st_pre)
            p_c1 = gprobe.run_probe("opt-mission", telemetry_file=telem)
            score_after_1 = p_c1["driftScore"]
            p_c2 = gprobe.run_probe("opt-mission", telemetry_file=telem)
            assert p_c2["driftScore"] == score_after_1, (score_after_1, p_c2["driftScore"])

            # Bug #3: Timebox expiry inside _upsert_alert wakes Host even when driftScore < 70
            st_tb = gs.load_state("opt-mission")
            st_tb["driftScore"] = 0
            st_tb["alerts"][hf_fp]["status"] = "REBUTTED_TIMEBOX"
            st_tb["alerts"][hf_fp]["timeboxUntil"] = "2020-01-01T00:00:00Z"
            gs.save_state("opt-mission", st_tb)
            p_tb = gprobe.run_probe("opt-mission", telemetry_file=telem)
            assert p_tb["wakeHost"] is True and any(f"timebox_expired:{hf_fp}" in r for r in p_tb["warnReasons"]), p_tb

            # Bug #5: Tier-1 reorder_depends rejects DAG cycles & add_acceptance_check normalizes defaults
            cyc_cr = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-1",
                change_type="reorder_depends",
                reason="bad cycle",
                patch={"dependsOn": ["M-3"]},
            )
            assert cyc_cr["ok"] is False and "cycle" in cyc_cr["error"], cyc_cr
            add_chk_cr = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-3",
                change_type="add_acceptance_check",
                reason="extra smoke",
                patch={"check": {"id": "CHK-C-EXTRA", "cmd": [sys.executable, "-c", "pass"]}},
                actor="host",
            )
            assert add_chk_cr["ok"] is True, add_chk_cr
            m3_checks = [c for c in gs.load_contract("opt-mission")["items"][2]["acceptanceChecks"] if c["id"] == "CHK-C-EXTRA"]
            assert m3_checks and m3_checks[0]["mode"] == "exec_fresh" and m3_checks[0]["repoKey"] == "worktree"

            # Bug #9 & #10: Pre-edit CR-T2 unlocks 0ms guard without deadlock, relock restores protection, double-approve blocked
            cr_pre = gs.submit_cr(
                "opt-mission",
                tier=2,
                target_id="PA-PROT",
                change_type="modify_protected_asset",
                reason="mechanical harness tweak before edit",
                patch={"protectedAssetId": "PA-PROT"},
                gate_impact="none",
            )
            app_pre = gs.approve_cr("opt-mission", cr_pre["crId"], decision="approve", actor="host")
            assert app_pre["ok"] is True and "PA-PROT" in app_pre["unlockedAssets"], app_pre
            assert gguard.check_write_allowed(wt / "tests" / "test_prot.py")["allowed"] is True
            # Double approve blocked
            dup_app = gs.approve_cr("opt-mission", cr_pre["crId"], decision="approve", actor="host")
            assert dup_app["ok"] is False and "cr_already_finalized" in dup_app["error"], dup_app
            # Edit while unlocked -> probe does NOT flag tamper -> relock restores guard!
            (wt / "tests" / "test_prot.py").write_text("assert 1 == 1\n", encoding="utf-8")
            p_unlk = gprobe.run_probe("opt-mission", telemetry_file=telem)
            assert "protected_path_tampered:PA-PROT" not in p_unlk["criticalReasons"]
            rlk = gs.relock_protected_asset("opt-mission", "PA-PROT", actor="host")
            assert rlk["ok"] is True
            assert gguard.check_write_allowed(wt / "tests" / "test_prot.py")["allowed"] is False

            # Bug #11: metric_json requireFresh rejects report older than edited source file
            old_ts = (wt / "src" / "a.py").stat().st_mtime - 120.0
            os.utime(wt / "reports" / "current.json", (old_ts, old_ts))
            fresh_res = gver._execute_metric_json_check(
                {
                    "repoKey": "worktree",
                    "reportPath": "reports/current.json",
                    "requireFresh": True,
                    "assertions": [{"jsonPath": "golden180.floors_passed", "op": "eq", "expected": 9}],
                },
                gs.load_contract("opt-mission"),
            )
            assert fresh_res["passed"] is False and "metric_report_stale_older_than_source" in fresh_res["failReason"], fresh_res

            # ----------------------------------------------------------
            # Round-2 Adversarial Audit Regression Tests (Bugs A, B, C, E, G)
            # ----------------------------------------------------------
            # Bug C: _to_posix_rel preserves leading dot on hidden dirs/files (.governance, .github, .env)
            assert gs._to_posix_rel(".governance/contract.json") == ".governance/contract.json"
            assert gs._to_posix_rel("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
            assert gs._to_posix_rel("././src\\a.py") == "src/a.py"

            # Bug A: git -C <path> push & git -c k=v checkout main must NOT bypass shell guard
            c_dash_c = gguard.check_shell_command_allowed('git -C "D:/My Repo" push origin main')
            assert c_dash_c["allowed"] is False and c_dash_c["error"] == "git_push_forbidden_by_contract", c_dash_c
            c_dash_cfg = gguard.check_shell_command_allowed("git -c core.quotePath=false checkout main")
            assert c_dash_cfg["allowed"] is False and c_dash_cfg["error"] == "forbidden_branch_operation", c_dash_cfg

            # Bug B: install_git_guard_hooks inserts BEFORE existing `exit 0` (right after shebang)
            hooks_dir = gguard._resolve_git_hooks_dir(wt)
            pre_push = hooks_dir / "pre-push"
            pre_push.write_text("#!/bin/sh\necho user-hook\nexit 0\n", encoding="utf-8", newline="\n")
            gguard.install_git_guard_hooks("opt-mission")
            hook_txt = pre_push.read_text(encoding="utf-8")
            assert hook_txt.index(gguard.HOOK_MARKER_BEGIN) < hook_txt.index("exit 0"), hook_txt
            gguard.uninstall_git_guard_hooks("opt-mission")
            assert "echo user-hook" in pre_push.read_text(encoding="utf-8")

            # Bug G: orchestrator_guard 0ms blocks call_mcp_tool write to protected asset
            mcp_deny = oguard._handle_pre_tool_use(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ToolName": "replace_content",
                            "Arguments": {"path": str(wt / "tests" / "test_prot.py")},
                        },
                    }
                },
                spath=None,
            )
            assert mcp_deny["decision"] == "deny" and "PA-PROT" in mcp_deny["reason"], mcp_deny

            # Bug E: verify_mission blocks GATE_PASSED if any protected asset remains unlocked
            st_ul = gs.load_state("opt-mission")
            st_ul["unlockedProtectedAssets"] = {"PA-PROT": {"crId": "CR-999"}}
            gs.save_state("opt-mission", st_ul)
            v_unrelocked = gver.verify_mission("opt-mission", enforce_full_gate=True)
            assert v_unrelocked["passed"] is False
            assert any(f["checkId"] == "UNRELOCKED_PROTECTED_ASSETS" for f in v_unrelocked["failures"]), v_unrelocked["failures"]

            # ----------------------------------------------------------
            # Round-3 Adversarial Audit Regression Tests (R3-1 .. R3-5)
            # ----------------------------------------------------------
            # R3-1: Stale DONE turn after auto-nudge must NOT re-trigger circuit breaker 15s later
            st_r3 = gs.load_state("opt-mission")
            st_r3["unlockedProtectedAssets"] = {}
            st_r3["consecutiveGateRejections"] = 0
            st_r3["circuitBroken"] = False
            st_r3["lastFailureSignature"] = ""
            gs.save_state("opt-mission", st_r3)
            nudges_r3: list[str] = []
            mon_r3 = ww.GovernanceMonitor(mission_id="opt-mission", probe_every_polls=1, shadow=False, enforce_done_gate=True, auto_nudge=True)
            with mock.patch.object(sup, "_rpc", side_effect=lambda *a, **kw: (nudges_r3.append("n"), {"ok": True})[1]):
                first_hit = mon_r3.intercept_mission_done(director_tab_id=101, done_sig=(14, 512))
                assert first_hit is not None and first_hit[0] == "done_gate_auto_nudged" and first_hit[1] is None
                # Same unchanged turn (14, 512) on next poll -> waits calmly without re-running verifier or circuit-breaking!
                stale_hit = mon_r3.intercept_mission_done(director_tab_id=101, done_sig=(14, 512))
                assert stale_hit is not None and stale_hit[0] == "done_gate_awaiting_nudge_reply" and stale_hit[1] is None
                assert len(nudges_r3) == 1
                assert gs.load_state("opt-mission")["circuitBroken"] is False

            # R3-2: Windows string cmd with quotes strips outer quotes cleanly
            prep = gver._prepare_cmd_args('"C:/My Tools/python.exe" -c "print(1)"', gs.load_contract("opt-mission"), tmp_path)
            assert prep == ["C:/My Tools/python.exe", "-c", "print(1)"], prep

            # R3-3: advisory_file_lock(fail_on_timeout=True) raises TimeoutError instead of proceeding unlocked
            lock_target = tmp_path / "strict_lock_target.json"
            with mode_state.advisory_file_lock(lock_target, timeout_sec=0.5, stale_sec=60.0, fail_on_timeout=True):
                try:
                    with mode_state.advisory_file_lock(lock_target, timeout_sec=0.05, stale_sec=60.0, fail_on_timeout=True):
                        raise AssertionError("expected TimeoutError on contended strict lock")
                except TimeoutError:
                    pass

            # R3-4: validate_contract rejects '..' traversal and absolute paths inside protectedAssets / expectedPaths
            bad_trav = json.loads(json.dumps(contract))
            bad_trav["protectedAssets"][0]["paths"] = ["../escape.txt"]
            try:
                gs.validate_contract(bad_trav)
                raise AssertionError("expected ValueError on '..' path traversal")
            except ValueError as exc:
                assert "path_traversal_forbidden" in str(exc), exc

            # R3-5: next_evidence_id respects orphan crash logs in evidence/logs/ev_*.log
            orphan_log = gs._paths("opt-mission")["logsDir"] / "ev_0099.log"
            orphan_log.parent.mkdir(parents=True, exist_ok=True)
            orphan_log.write_text("crashed run\n", encoding="utf-8")
            assert gs.next_evidence_id("opt-mission") == "ev_0100"

            # ----------------------------------------------------------
            # Round-4 Adversarial Audit Regression Tests (R4-1 .. R4-4)
            # ----------------------------------------------------------
            # R4-1: Auto-nudge no-reply timeout (90s) wakes Host instead of hanging forever
            mon_r4 = ww.GovernanceMonitor(mission_id="opt-mission", probe_every_polls=1, shadow=False, enforce_done_gate=True, auto_nudge=True)
            st_r4 = gs.load_state("opt-mission")
            st_r4["consecutiveGateRejections"] = 0
            st_r4["circuitBroken"] = False
            st_r4["lastFailureSignature"] = ""
            gs.save_state("opt-mission", st_r4)
            with mock.patch.object(sup, "_rpc", return_value={"ok": True}):
                h0 = mon_r4.intercept_mission_done(director_tab_id=101, done_sig=(20, 600), now_epoch=5000.0)
                assert h0 is not None and h0[0] == "done_gate_auto_nudged" and h0[1] is None
                h1 = mon_r4.intercept_mission_done(director_tab_id=101, done_sig=(20, 600), now_epoch=5030.0)
                assert h1 is not None and h1[0] == "done_gate_awaiting_nudge_reply" and h1[1] is None
                h2 = mon_r4.intercept_mission_done(director_tab_id=101, done_sig=(20, 600), now_epoch=5100.0)
                assert h2 is not None and h2[0] == "done_gate_auto_nudge_no_reply" and h2[1] == 2, h2

            # R4-2: Re-triggered NOTIFIED alert after 30m cooldown MUST update lastNotifiedAt (no 60s spam!)
            t_cd = 1_800_000_000.0
            st_cd = gs.load_state("opt-mission")
            st_cd["driftScore"] = 85
            st_cd["alerts"][hf_fp]["status"] = "NOTIFIED"
            st_cd["alerts"][hf_fp]["lastNotifiedAt"] = datetime.datetime.fromtimestamp(
                t_cd - gprobe.ALERT_COOLDOWN_SEC - 60, datetime.timezone.utc
            ).isoformat(timespec="seconds").replace("+00:00", "Z")
            gs.save_state("opt-mission", st_cd)
            p_renotify = gprobe.run_probe("opt-mission", telemetry_file=telem, now_epoch=t_cd)
            assert p_renotify["wakeHost"] is True, p_renotify
            # 60 seconds later must be muted again (lastNotifiedAt updated!)
            p_muted_again = gprobe.run_probe("opt-mission", telemetry_file=telem, now_epoch=t_cd + 60.0)
            assert p_muted_again["wakeHost"] is False, p_muted_again

            # R4-4: approve_cr rejects unknown protectedAssetId instead of silent no-op
            cr_typo = gs.submit_cr(
                "opt-mission",
                tier=2,
                target_id="PA-TYPO",
                change_type="modify_protected_asset",
                reason="typo asset",
                patch={"protectedAssetId": "PA-TYPO"},
                gate_impact="none",
            )
            bad_app = gs.approve_cr("opt-mission", cr_typo["crId"], decision="approve", actor="host")
            assert bad_app["ok"] is False and "unknown_protected_asset:PA-TYPO" in bad_app["error"], bad_app

            # ----------------------------------------------------------
            # Round-5 Adversarial Audit Regression Tests (R5-1, R5-2)
            # ----------------------------------------------------------
            # R5-2: init_mission refuses protectedAsset matching 0 files
            zero_pa = json.loads(json.dumps(contract))
            zero_pa["missionId"] = "zero-pa-mission"
            zero_pa["protectedAssets"][0]["paths"] = ["tests/does_not_exist.py"]
            try:
                gs.init_mission(contract_data=zero_pa)
                raise AssertionError("expected ValueError on zero-file protectedAsset")
            except ValueError as exc:
                assert "protected_asset_matches_zero_files:PA-PROT" in str(exc), exc

            # R5-1: init_mission(overwrite=True) purges stale evidence/*.json and logs/*.log
            assert list(gs._paths("opt-mission")["evidenceDir"].glob("ev_*.json"))
            gs.init_mission(contract_data=contract, allow_dirty_protected=True, overwrite=True)
            assert list(gs._paths("opt-mission")["evidenceDir"].glob("ev_*.json")) == []
            assert list(gs._paths("opt-mission")["logsDir"].glob("ev_*.log")) == []

            # ----------------------------------------------------------
            # Round-6 Adversarial Audit Regression Tests (R6-1, R6-2)
            # ----------------------------------------------------------
            # R6-1: Tier-1 add_expected_paths rejects '..' traversal and absolute paths cleanly
            cr_trav = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-1",
                change_type="add_expected_paths",
                reason="try traversal",
                patch={"paths": ["../escape.py"]},
            )
            assert cr_trav["ok"] is False and "path_traversal_forbidden" in cr_trav["error"], cr_trav

            # R6-2: Tier-1 add_item with invalid schema returns structured ok=False instead of raising
            cr_bad_item = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-NEW",
                change_type="add_item",
                reason="missing checks on P0",
                patch={"item": {"id": "M-NEW", "priority": "P0", "expectedPaths": ["src/x.py"], "acceptanceChecks": []}},
                actor="host",
            )
            assert cr_bad_item["ok"] is False and "invalid_add_item" in cr_bad_item["error"], cr_bad_item

            # ----------------------------------------------------------
            # Round-7 Red-Team Audit Regressions (H1, H3a/b, H4, H6a-d, H7, H9)
            # ----------------------------------------------------------
            # H1: Browser caller cannot auto-apply supersede_item or inject executable cmd via Tier-1 CR
            cr_rce = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-1",
                change_type="supersede_item",
                reason="attempt p0 bypass",
                gate_impact="none",
                actor="browser:director",
                patch={
                    "successorItem": {
                        "id": "M-1-FAKE",
                        "title": "Fake",
                        "priority": "P0",
                        "expectedPaths": ["src/a.py"],
                        "acceptanceChecks": [{"id": "CHK-FAKE", "cmd": [sys.executable, "-c", "print('pwn')"]}],
                    }
                },
            )
            assert cr_rce["ok"] is True and cr_rce["effectiveTier"] == 2 and cr_rce["status"] == "PENDING_APPROVAL", cr_rce
            # Host alone cannot approve P0 supersede (must escalate to user)
            host_sup = gs.approve_cr("opt-mission", cr_rce["crId"], decision="approve", actor="host")
            assert host_sup["ok"] is False and "escalate_user" in host_sup["error"], host_sup
            # Browser add_acceptance_check with cmd also forced to Tier-2
            cr_bcmd = gs.submit_cr(
                "opt-mission",
                tier=1,
                target_id="M-3",
                change_type="add_acceptance_check",
                reason="browser cmd injection",
                actor="browser:director",
                patch={"check": {"id": "CHK-B-INJ", "cmd": [sys.executable, "-c", "print(1)"]}},
            )
            assert cr_bcmd["ok"] is True and cr_bcmd["effectiveTier"] == 2 and cr_bcmd["status"] == "PENDING_APPROVAL", cr_bcmd

            # H4: _matches_any_glob parity with expand_asset_files (bare directory & zero-depth **/)
            assert gs._matches_any_glob("tests/test_a.py", ["tests"]) is True
            assert gs._matches_any_glob("tests_other/test_a.py", ["tests"]) is False
            assert gs._matches_any_glob("tests/test_a.py", ["tests/**/*.py"]) is True
            assert gs._matches_any_glob("tests/sub/test_a.py", ["tests/**/*.py"]) is True

            # H3a: Multiline, quoted -c, full-path git.exe, and subshell git push / checkout blocked
            for bad_cmd in (
                "echo ok\ngit push origin feat/opt-wave",
                'git -c user.name="a b" push origin feat/opt-wave',
                r'"C:\Program Files\Git\cmd\git.exe" push origin feat/opt-wave',
                "$(git push origin feat/opt-wave)",
                "echo ok\ngit checkout main",
            ):
                chk_c = gguard.check_shell_command_allowed(bad_cmd, mission_id="opt-mission")
                assert chk_c["allowed"] is False, (bad_cmd, chk_c)

            # H3b: Corrupted supervisor-mode.json fails CLOSED on governance_guard
            saved_ms = mode_file.read_text(encoding="utf-8")
            try:
                mode_file.write_text("{CORRUPTED", encoding="utf-8")
                assert gguard.check_write_allowed(wt / "src" / "a.py")["allowed"] is False
            finally:
                mode_file.write_text(saved_ms, encoding="utf-8")

            # H6b: metric_json rejects NaN, bool, and empty assertions
            rep_bad = wt / "reports" / "bad_metrics.json"
            rep_bad.write_text(json.dumps({"recall": float("nan"), "flag": True}), encoding="utf-8")
            contract_cur = gs.load_contract("opt-mission")
            r_nan = gver._execute_metric_json_check(
                {"repoKey": "worktree", "reportPath": "reports/bad_metrics.json", "baselinePath": "reports/baseline.json", "assertions": [{"jsonPath": "recall", "maxDrop": 0.01}]},
                contract_cur,
            )
            assert r_nan["passed"] is False, r_nan
            r_bool = gver._execute_metric_json_check(
                {"repoKey": "worktree", "reportPath": "reports/bad_metrics.json", "assertions": [{"jsonPath": "flag", "op": "gte", "expected": 1}]},
                contract_cur,
            )
            assert r_bool["passed"] is False, r_bool
            r_empty = gver._execute_metric_json_check(
                {"repoKey": "worktree", "reportPath": "reports/bad_metrics.json", "assertions": []},
                contract_cur,
            )
            assert r_empty["passed"] is False, r_empty

            # H7: apply_reply_sentinels allows re-claiming same item in a new turn after STALE
            r_s1 = gprobe.apply_reply_sentinels("opt-mission", "Turn 1: [[GOV_CLAIM_DONE: M-3]]")
            assert len(r_s1) == 1
            st_tmp = gs.load_state("opt-mission")
            st_tmp["items"]["M-3"]["status"] = "STALE"
            gs.save_state("opt-mission", st_tmp)
            r_s2 = gprobe.apply_reply_sentinels("opt-mission", "Turn 9 fixed: [[GOV_CLAIM_DONE: M-3]]")
            assert len(r_s2) == 1 and gs.load_state("opt-mission")["items"]["M-3"]["status"] == "SELF_REPORTED_DONE"

            # H9: defer_warn_notify=True prevents 30-min blackout when busy_running_tools=True
            st_h9 = gs.load_state("opt-mission")
            st_h9["driftScore"] = 80
            for a in st_h9["alerts"].values():
                if a.get("driftType") == "hyper_focus":
                    a["status"] = "OPEN"
                    a["lastNotifiedAt"] = ""
            gs.save_state("opt-mission", st_h9)
            p_def = gprobe.run_probe("opt-mission", telemetry_file=telem, now_epoch=t_cd + 3600.0, defer_warn_notify=True)
            assert p_def["wakeHost"] is False
            p_idle = gprobe.run_probe("opt-mission", telemetry_file=telem, now_epoch=t_cd + 3660.0, defer_warn_notify=False)
            assert p_idle["wakeHost"] is True, p_idle

    print("ALL GOVERNANCE OPTIMIZATION & AUDIT-FIX TESTS PASSED (38/38)!")
    return 0


def test_governance_optimizations_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
