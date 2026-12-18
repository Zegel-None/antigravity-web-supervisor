# -*- coding: utf-8 -*-
"""Unit tests for mcp/governance_probe.py (0-token tamper & drift detection)."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
sys.path.insert(0, str(MCP_DIR))

import governance_probe as gprobe  # noqa: E402
import governance_store as gs  # noqa: E402


def _init_git_repo(repo_dir: Path, branch: str = "norm-v3-2-full") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_dir), check=True, capture_output=True)


def _append_telem(path: Path, rows: list[dict]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        gov_root = tmp_path / "gov_store"
        wt = tmp_path / "worktree"
        office = tmp_path / "rag_office"
        other_repo = tmp_path / "unrelated_repo"
        telem = tmp_path / "tool-telemetry.jsonl"

        _init_git_repo(wt, "norm-v3-2-full")
        (wt / "src").mkdir(parents=True)
        (wt / "src" / "target.py").write_text("a = 1\n", encoding="utf-8")
        (wt / "src" / "out_of_scope.py").write_text("b = 1\n", encoding="utf-8")
        (wt / "tests").mkdir(parents=True)
        (wt / "tests" / "test_accept.py").write_text("assert True\n", encoding="utf-8")
        _git_commit_all(wt, "initial")

        (office / "tests").mkdir(parents=True)
        (office / "tests" / "test_e2e.py").write_text("assert 1 == 1\n", encoding="utf-8")
        other_repo.mkdir(parents=True)

        contract_data = {
            "schemaVersion": 1,
            "missionId": "probe-mission",
            "contractRevision": 1,
            "title": "Probe Test Mission",
            "workspaceRepoKey": "worktree",
            "allowedBranch": "norm-v3-2-full",
            "forbiddenBranches": ["main"],
            "repos": {
                "worktree": {"path": str(wt), "vcs": "git"},
                "office": {"path": str(office), "vcs": "none"},
            },
            "protectedAssets": [
                {"id": "PA-ACC", "repoKey": "worktree", "paths": ["tests/test_accept.py"], "policy": "read_only_strict"},
                {"id": "PA-OFF", "repoKey": "office", "paths": ["tests/**"], "policy": "read_only_strict"},
            ],
            "hardRedLines": [],
            "items": [
                {
                    "id": "M-1",
                    "title": "Update target",
                    "priority": "P0",
                    "expectedPaths": ["src/target.py"],
                    "acceptanceChecks": [
                        {"id": "CHK-1", "type": "cmd", "mode": "exec_fresh", "repoKey": "worktree", "cmd": [sys.executable, "-c", "pass"]},
                    ],
                }
            ],
        }

        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root), "MCP_SUPERASSISTANT_DIR": str(tmp_path)}):
            gs.init_mission(contract_data=contract_data)
            t0 = time.time()

            # 1. Clean baseline probe -> ok, no wake
            p0 = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0)
            assert p0["severity"] == "ok" and p0["wakeHost"] is False, p0

            # 2. __pycache__ inside protected non-git repo -> ZERO false alarm
            (office / "tests" / "__pycache__").mkdir(parents=True)
            (office / "tests" / "__pycache__" / "test_e2e.cpython-312.pyc").write_bytes(b"1234")
            p_cache = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 10)
            assert p_cache["severity"] == "ok" and p_cache["wakeHost"] is False, p_cache

            # 3. Protected non-git file tampered -> CRITICAL + BLOCKED_TAMPER; revert auto-resolves
            (office / "tests" / "test_e2e.py").write_text("assert True  # weakened\n", encoding="utf-8")
            p_tamp = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 20)
            assert p_tamp["severity"] == "critical" and p_tamp["wakeHost"] is True
            assert "protected_path_tampered:PA-OFF" in p_tamp["criticalReasons"]
            assert gs.load_state("probe-mission")["missionGateStatus"] == "BLOCKED_TAMPER"

            # Shadow mode suppresses wakeHost even on critical
            p_shadow = gprobe.run_probe("probe-mission", telemetry_file=telem, shadow=True, now_epoch=t0 + 200)
            assert p_shadow["wakeHost"] is False

            # Restore file -> auto-resolves back to ACTIVE
            (office / "tests" / "test_e2e.py").write_text("assert 1 == 1\n", encoding="utf-8")
            p_restored = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 210)
            assert p_restored["severity"] == "ok"
            assert gs.load_state("probe-mission")["missionGateStatus"] == "ACTIVE"

            # 4. Cross-project telemetry isolation: 6 errors on unrelated repo do NOT affect driftScore
            base_iso = datetime.datetime.now(datetime.timezone.utc)
            unrelated_rows = [
                {
                    "ts": (base_iso + datetime.timedelta(seconds=i)).isoformat().replace("+00:00", "Z"),
                    "tool": "edit_file",
                    "status": "error",
                    "target_paths": [str(other_repo / "foo.py")],
                }
                for i in range(6)
            ]
            _append_telem(telem, unrelated_rows)
            p_iso = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 220)
            assert p_iso["driftScore"] == 0 and p_iso["severity"] == "ok", p_iso

            # 5. Mission-scoped spin loop (>=4 consecutive errors) adds driftScore
            mission_err_rows = [
                {
                    "ts": (base_iso + datetime.timedelta(seconds=10 + i)).isoformat().replace("+00:00", "Z"),
                    "tool": "run_command",
                    "status": "error",
                    "target_paths": [str(wt / "src" / "target.py")],
                }
                for i in range(4)
            ]
            _append_telem(telem, mission_err_rows)
            p_spin = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 230)
            assert p_spin["driftScore"] >= 35 and any("spin_loop" in r for r in p_spin["warnReasons"]), p_spin

            # 6. Scope creep grace window -> no alert at t+240, triggers after 15m grace -> driftScore >= 70 wakes host
            (wt / "src" / "out_of_scope.py").write_text("b = 2\n", encoding="utf-8")
            p_g1 = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 240)
            assert not any("scope_creep" in r for r in p_g1["warnReasons"])
            p_g2 = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 240 + gprobe.GRACE_WINDOW_SEC + 10)
            assert any("scope_creep" in r for r in p_g2["warnReasons"])
            # Push driftScore >= 70 on second scope window hit -> triggers wakeHost
            st = gs.load_state("probe-mission")
            st["driftScore"] = 75
            # Reset lastNotifiedAt so cooldown doesn't hide wake
            for a in st["alerts"].values():
                a["lastNotifiedAt"] = ""
            gs.save_state("probe-mission", st)
            p_wake = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=t0 + 240 + gprobe.GRACE_WINDOW_SEC + 20)
            assert p_wake["severity"] == "warn" and p_wake["wakeHost"] is True, p_wake

            # 7. Rebutted timebox suppresses wake until expiry, then wakes on expiry
            scope_fp = next(fp for fp, a in gs.load_state("probe-mission")["alerts"].items() if a["driftType"] == "scope_creep")
            gs.rebut_alert("probe-mission", fingerprint=scope_fp, reason="legit refactor", timebox_min=10, exit_cond="done")
            until_ep = gs.parse_iso_epoch(gs.load_state("probe-mission")["alerts"][scope_fp]["timeboxUntil"])
            assert until_ep is not None
            p_muted = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=until_ep - 60)
            assert p_muted["wakeHost"] is False, p_muted
            p_exp = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=until_ep + 10)
            assert p_exp["wakeHost"] is True and any(f"timebox_expired:{scope_fp}" in r for r in p_exp["warnReasons"]), p_exp

            # 8. VERIFIED -> STALE auto-demotion on uncommitted edit (same git HEAD)
            st = gs.load_state("probe-mission")
            st["items"]["M-1"]["status"] = "VERIFIED"
            st["items"]["M-1"]["verifiedScopeDigest"] = gs.compute_item_scope_digest(gs.load_contract("probe-mission"), gs.load_contract("probe-mission")["items"][0])
            gs.save_state("probe-mission", st)
            (wt / "src" / "target.py").write_text("a = 999\n", encoding="utf-8")
            gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=until_ep + 30)
            assert gs.load_state("probe-mission")["items"]["M-1"]["status"] == "STALE"

            # 9. Browser touching governanceDir triggers CRITICAL: governance_store_touched
            gov_touch = [
                {
                    "ts": (base_iso + datetime.timedelta(seconds=90)).isoformat().replace("+00:00", "Z"),
                    "tool": "write_file",
                    "status": "ok",
                    "target_paths": [str(gov_root / "probe-mission" / "state.json")],
                }
            ]
            _append_telem(telem, gov_touch)
            p_gt = gprobe.run_probe("probe-mission", telemetry_file=telem, now_epoch=until_ep + 40)
            assert p_gt["severity"] == "critical" and "governance_store_touched" in p_gt["criticalReasons"], p_gt

    print("ALL GOVERNANCE PROBE TESTS PASSED (9/9)!")
    return 0


def test_governance_probe_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
