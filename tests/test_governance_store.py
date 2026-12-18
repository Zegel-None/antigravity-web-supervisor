# -*- coding: utf-8 -*-
"""Unit tests for mcp/governance_store.py and mcp/governance_cli.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
sys.path.insert(0, str(MCP_DIR))

import governance_store as gs  # noqa: E402
import mode_state  # noqa: E402


def _init_git_repo(repo_dir: Path, branch: str = "norm-v3-2-full") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_dir), check=True, capture_output=True)


def main() -> int:
    # 1. Validate shipped RAG-Retrieval Wave 2 contract JSON schema
    shipped = ROOT / "config" / "missions" / "rag_retrieval_norm_v32_wave2.contract.json"
    raw_shipped = json.loads(shipped.read_text(encoding="utf-8"))
    validated_shipped = gs.validate_contract(raw_shipped)
    assert validated_shipped["missionId"] == "rag-retrieval-norm-v32-wave2"
    assert len(validated_shipped["items"]) == 5

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        gov_root = tmp_path / "gov_store"
        wt = tmp_path / "worktree"
        office = tmp_path / "rag_office"
        _init_git_repo(wt, "norm-v3-2-full")

        (wt / "src").mkdir(parents=True)
        (wt / "src" / "mod.py").write_text("x = 1\n", encoding="utf-8")
        (wt / "eval").mkdir(parents=True)
        (wt / "eval" / "runner.py").write_text("print('ok')\n", encoding="utf-8")
        _git_commit_all(wt, "initial")

        # Non-git repo (like RAG-Office) with __pycache__ noise
        (office / "tests" / "__pycache__").mkdir(parents=True)
        (office / "tests" / "test_e2e.py").write_text("assert True\n", encoding="utf-8")
        (office / "tests" / "__pycache__" / "test_e2e.cpython-312.pyc").write_bytes(b"bytecode")

        contract_data = {
            "schemaVersion": 1,
            "missionId": "test-mission-01",
            "contractRevision": 1,
            "title": "Test Mission",
            "workspaceRepoKey": "worktree",
            "allowedBranch": "norm-v3-2-full",
            "forbiddenBranches": ["main"],
            "forbidGitPush": True,
            "requireCleanForGate": True,
            "repos": {
                "worktree": {"path": str(wt), "vcs": "git"},
                "office": {"path": str(office), "vcs": "none"},
            },
            "protectedAssets": [
                {"id": "PA-EVAL", "repoKey": "worktree", "paths": ["eval/runner.py"], "policy": "no_modify_without_cr_t2"},
                {"id": "PA-OFFICE", "repoKey": "office", "paths": ["tests/**"], "policy": "read_only_strict"},
            ],
            "hardRedLines": [
                {"id": "RL-1", "desc": "Always ok", "type": "cmd", "mode": "exec_fresh", "repoKey": "worktree", "cmd": [sys.executable, "-c", "print('ok')"]},
            ],
            "items": [
                {
                    "id": "M-1",
                    "title": "Implement mod",
                    "priority": "P0",
                    "expectedPaths": ["src/mod.py"],
                    "acceptanceChecks": [
                        {"id": "CHK-1", "type": "cmd", "mode": "exec_fresh", "repoKey": "worktree", "cmd": [sys.executable, "-c", "print('pass')"]},
                    ],
                }
            ],
        }

        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root), "MCP_SUPERASSISTANT_DIR": str(tmp_path)}):
            # 2. Clean baseline guard: dirty protected git file blocks init unless allow_dirty_protected=True
            (wt / "eval" / "runner.py").write_text("print('tampered_before_init')\n", encoding="utf-8")
            try:
                gs.init_mission(contract_data=contract_data)
                raise AssertionError("expected ValueError on dirty protected baseline")
            except ValueError as exc:
                assert "dirty_protected_baseline:PA-EVAL" in str(exc), exc

            # Restore clean and initialize properly
            (wt / "eval" / "runner.py").write_text("print('ok')\n", encoding="utf-8")
            res = gs.init_mission(contract_data=contract_data)
            assert res["ok"] is True
            assert res["protectedAssetCount"] == 2
            # Verify __pycache__ was excluded from non-git PA-OFFICE hash
            manifest = gs.load_manifest("test-mission-01")
            assert list(manifest["assets"]["PA-OFFICE"]["files"].keys()) == ["tests/test_e2e.py"]
            # STATUS.md lives out-of-band, never in worktree
            assert Path(res["statusPath"]).exists()
            assert not (wt / "STATUS.md").exists()

            # 3. Ledger hash-chain verification + tamper detection
            chain = gs.verify_ledger_chain("test-mission-01")
            assert chain["ok"] is True and chain["count"] == 1, chain

            # 4. claim_done only advances to SELF_REPORTED_DONE (never VERIFIED)
            cl = gs.claim_done("test-mission-01", ["M-1"], note="done locally")
            assert cl["ok"] is True
            st = gs.load_state("test-mission-01")
            assert st["items"]["M-1"]["status"] == "SELF_REPORTED_DONE"

            # 5. Tier-1 CR auto-applies & bumps revision
            cr1 = gs.submit_cr(
                "test-mission-01",
                tier=1,
                target_id="M-1",
                change_type="add_expected_paths",
                reason="split helper module",
                patch={"paths": ["src/helper.py"]},
                gate_impact="none",
            )
            assert cr1["ok"] is True and cr1["effectiveTier"] == 1 and cr1["contractRevision"] == 2, cr1
            c_after = gs.load_contract("test-mission-01")
            assert "src/helper.py" in c_after["items"][0]["expectedPaths"]

            # 6. Smuggling gate relaxation as Tier-1 is forced to Tier-2 and NOT auto-applied
            cr2 = gs.submit_cr(
                "test-mission-01",
                tier=1,
                target_id="M-1",
                change_type="update_budget",
                reason="try relaxing gate",
                patch={},
                gate_impact="relaxed",
            )
            assert cr2["ok"] is True and cr2["effectiveTier"] == 2 and cr2["requiresUserApproval"] is True, cr2
            # Host MUST be code-forbidden from approving gate relaxation
            host_deny = gs.approve_cr("test-mission-01", cr2["crId"], decision="approve", actor="host")
            assert host_deny["ok"] is False and host_deny["error"] == "host_cannot_approve_gate_relaxation_escalate_user", host_deny
            # User CAN approve
            user_ok = gs.approve_cr("test-mission-01", cr2["crId"], decision="approve", actor="user", note="approved by client")
            assert user_ok["ok"] is True and user_ok["status"] == "APPROVED_T2"

            # 7. Mechanical Tier-2 CR on protected asset can be co-signed by Host and updates manifest
            (wt / "eval" / "runner.py").write_text("print('fixed_harness')\n", encoding="utf-8")
            cr3 = gs.submit_cr(
                "test-mission-01",
                tier=2,
                target_id="PA-EVAL",
                change_type="modify_protected_asset",
                reason="fix harness bug without lowering bar",
                patch={"protectedAssetId": "PA-EVAL"},
                gate_impact="none",
            )
            assert cr3["ok"] is True and cr3["effectiveTier"] == 2
            host_ok = gs.approve_cr("test-mission-01", cr3["crId"], decision="approve", actor="host", note="verified invariant preserved")
            assert host_ok["ok"] is True and "PA-EVAL" in host_ok["refreshedAssets"], host_ok

            # 8. Alert rebuttal rules: CRITICAL forbidden, WARN bounded <=45m & max 2 rounds
            st = gs.load_state("test-mission-01")
            st["alerts"]["crit_fp"] = {"fingerprint": "crit_fp", "severity": "critical", "driftType": "protected_path_tampered", "status": "OPEN"}
            st["alerts"]["warn_fp"] = {"fingerprint": "warn_fp", "severity": "warn", "driftType": "scope_creep", "status": "OPEN"}
            gs.save_state("test-mission-01", st)

            r_crit = gs.rebut_alert("test-mission-01", fingerprint="crit_fp", reason="please ignore", timebox_min=20)
            assert r_crit["ok"] is False and r_crit["error"] == "cannot_rebut_critical_alert"

            r1 = gs.rebut_alert("test-mission-01", fingerprint="warn_fp", reason="fixing edge bug", timebox_min=99, exit_cond="pytest green")
            assert r1["ok"] is True and r1["timeboxMin"] == 45 and r1["round"] == 1
            r2 = gs.rebut_alert("test-mission-01", fingerprint="warn_fp", reason="need 15m more", timebox_min=30)
            assert r2["ok"] is True and r2["timeboxMin"] == 20 and r2["round"] == 2
            r3 = gs.rebut_alert("test-mission-01", fingerprint="warn_fp", reason="round 3", timebox_min=10)
            assert r3["ok"] is False and r3["error"] == "rebut_round_limit_exceeded"

            # 9. Audit Packet compactness & KPI report exemption disclosure
            pkt = gs.build_audit_packet("test-mission-01")
            assert len(json.dumps(pkt, ensure_ascii=False).encode("utf-8")) < 1536, pkt
            kpi = gs.build_kpi_report("test-mission-01")
            assert kpi["ledgerIntegrity"]["ok"] is True
            assert len(kpi["mandatoryExemptionDisclosure"]["approvedTier2Crs"]) == 2

            # 10. Ledger corruption detection
            ledger_p = gs._paths("test-mission-01")["ledger"]
            raw_ledger = ledger_p.read_text(encoding="utf-8")
            ledger_p.write_text(raw_ledger.replace("MISSION_INITIALIZED", "TAMPERED_EVENT", 1), encoding="utf-8")
            broken = gs.verify_ledger_chain("test-mission-01")
            assert broken["ok"] is False and "ledger_hash_mismatch" in broken["error"], broken

            # 11. CLI smoke test
            contract_file = tmp_path / "c.json"
            contract_file.write_text(json.dumps(contract_data), encoding="utf-8")
            (wt / "eval" / "runner.py").write_text("print('ok')\n", encoding="utf-8")
            env = {**os.environ, "WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root), "MCP_SUPERASSISTANT_DIR": str(tmp_path)}
            cli_init = subprocess.run(
                [sys.executable, str(MCP_DIR / "governance_cli.py"), "init", "--contract", str(contract_file), "--overwrite", "--bind"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert cli_init.returncode == 0, cli_init.stdout + cli_init.stderr
            assert mode_state.load_mode_state(tmp_path / "supervisor-mode.json")["missionId"] == "test-mission-01"

            # 12. MCP web_governance tool roundtrip (host vs browser caller enforcement)
            import supervisor_mcp as sup

            mfile = tmp_path / "supervisor-mode.json"
            mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, mission_id="", path=mfile)
            with mock.patch.dict(
                os.environ,
                {
                    "WEB_SUPERVISOR_MODE_FILE": str(mfile),
                    "WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root),
                    "MCP_SUPERASSISTANT_DIR": str(tmp_path),
                    "WEB_SUPERVISOR_CALLER": "host",
                },
            ):
                r_init = sup._handle_tool_call(
                    "web_governance",
                    {"action": "init_mission", "contract_path": str(contract_file), "overwrite": True, "bind_mode_state": True},
                )
                assert r_init["ok"] is True and r_init["boundInModeState"] is True, r_init

            with mock.patch.dict(
                os.environ,
                {
                    "WEB_SUPERVISOR_MODE_FILE": str(mfile),
                    "WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root),
                    "MCP_SUPERASSISTANT_DIR": str(tmp_path),
                    "WEB_SUPERVISOR_CALLER": "browser",
                },
            ):
                r_stat = sup._handle_tool_call("web_governance", {"action": "get_status"})
                assert r_stat["ok"] is True and r_stat["auditPacket"]["missionId"] == "test-mission-01", r_stat
                r_claim = sup._handle_tool_call("web_governance", {"action": "claim_done", "item_ids": ["M-1"]})
                assert r_claim["ok"] is True, r_claim
                r_forbid = sup._handle_tool_call("web_governance", {"action": "approve_cr", "cr_id": "CR-001", "decision": "approve"})
                assert r_forbid["ok"] is False and r_forbid["error"] == "governance_action_forbidden_for_browser_caller", r_forbid

    print("ALL GOVERNANCE STORE TESTS PASSED (12/12)!")
    return 0


def test_governance_store_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
