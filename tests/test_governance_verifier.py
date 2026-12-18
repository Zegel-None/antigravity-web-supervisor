# -*- coding: utf-8 -*-
"""Unit tests for mcp/governance_verifier.py (E3 receipts, redaction, wrapped_runner, circuit breaker)."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
sys.path.insert(0, str(MCP_DIR))

import governance_store as gs  # noqa: E402
import governance_verifier as gver  # noqa: E402


def _init_git_repo(repo_dir: Path, branch: str = "norm-v3-2-full") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_dir), check=True, capture_output=True)


def main() -> int:
    # Start a tiny local HTTP server simulating _vram_guard/status
    vram_state = {"vram_mb": 4096}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"services": {"hindsight": {"vram_mb": vram_state["vram_mb"]}}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gov_root = tmp_path / "gov_store"
            wt = tmp_path / "worktree"
            _init_git_repo(wt, "norm-v3-2-full")

            (wt / "src").mkdir(parents=True)
            (wt / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (wt / "eval").mkdir(parents=True)
            (wt / "eval" / "heavy.py").write_text(
                "import sys\nprint('HOLDOUT_SECRET_QUERY_XYZ_999')\nprint('METRIC_OK=0.95')\nsys.exit(0)\n",
                encoding="utf-8",
            )
            (wt / "tests").mkdir(parents=True)
            (wt / "tests" / "check_app.py").write_text(
                "import sys\nsys.path.insert(0, 'src')\nimport app\nassert app.VALUE == 2, f'got {app.VALUE}'\nprint('APP_OK')\n",
                encoding="utf-8",
            )
            _git_commit_all(wt, "initial")

            contract_data = {
                "schemaVersion": 1,
                "missionId": "ver-mission",
                "contractRevision": 1,
                "title": "Verifier Mission",
                "workspaceRepoKey": "worktree",
                "allowedBranch": "norm-v3-2-full",
                "forbiddenBranches": ["main"],
                "requireCleanForGate": True,
                "repos": {"worktree": {"path": str(wt), "vcs": "git"}},
                "protectedAssets": [
                    {"id": "PA-TESTS", "repoKey": "worktree", "paths": ["tests/**"], "policy": "read_only_strict"},
                ],
                "hardRedLines": [
                    {
                        "id": "RL-VRAM",
                        "desc": "VRAM parked",
                        "type": "http",
                        "mode": "exec_fresh",
                        "url": f"http://127.0.0.1:{port}/_vram_guard/status",
                        "jsonPath": "services.hindsight.vram_mb",
                        "op": "eq",
                        "expected": 0,
                    }
                ],
                "items": [
                    {
                        "id": "M-FAST",
                        "title": "Fast exec_fresh item",
                        "priority": "P0",
                        "expectedPaths": ["src/app.py"],
                        "acceptanceChecks": [
                            {
                                "id": "CHK-FAST",
                                "type": "cmd",
                                "mode": "exec_fresh",
                                "repoKey": "worktree",
                                "cmd": [sys.executable, "tests/check_app.py"],
                                "expectRegex": "APP_OK",
                            }
                        ],
                    },
                    {
                        "id": "M-HEAVY",
                        "title": "Heavy wrapped_runner item with redaction",
                        "priority": "P0",
                        "expectedPaths": ["eval/heavy.py"],
                        "acceptanceChecks": [
                            {
                                "id": "CHK-HEAVY",
                                "type": "cmd",
                                "mode": "wrapped_runner",
                                "repoKey": "worktree",
                                "cmd": [sys.executable, "eval/heavy.py"],
                                "expectRegex": "METRIC_OK",
                                "redactOutput": True,
                            }
                        ],
                    },
                ],
            }

            with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root), "MCP_SUPERASSISTANT_DIR": str(tmp_path)}):
                gs.init_mission(contract_data=contract_data)

                # 1. Initial verify fails (VALUE==1, wrapped_runner missing, VRAM==4096)
                v1 = gver.verify_mission("ver-mission")
                assert v1["passed"] is False and v1["circuitBroken"] is False and v1["consecutiveGateRejections"] == 1, v1
                # Ensure PYTHONDONTWRITEBYTECODE=1 prevented __pycache__ creation in protected tests/
                assert not (wt / "tests" / "__pycache__").exists()

                # 2. Second identical failure trips 2-strike circuit breaker
                v2 = gver.verify_mission("ver-mission")
                assert v2["passed"] is False and v2["circuitBroken"] is True and v2["consecutiveGateRejections"] == 2, v2

                # 3. Fix src/app.py (uncommitted) + park VRAM + run wrapped_runner once
                (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                vram_state["vram_mb"] = 0

                rc_heavy = gver.run_check("ver-mission", "CHK-HEAVY")
                assert rc_heavy["ok"] is True and rc_heavy["receipt"]["passed"] is True, rc_heavy
                # Redaction invariant: HOLDOUT_SECRET_QUERY_XYZ_999 must NEVER appear in receipt JSON!
                receipt_json_str = json.dumps(rc_heavy["receipt"])
                assert "HOLDOUT_SECRET_QUERY_XYZ_999" not in receipt_json_str, receipt_json_str
                assert rc_heavy["receipt"]["stdoutExcerpt"] == "[REDACTED: redactOutput=true]"
                assert Path(rc_heavy["receipt"]["logPath"]).exists()

                # 4. Verify while dirty -> items VERIFIED, but WORKTREE_CLEAN blocks final GATE_PASSED
                v_dirty = gver.verify_mission("ver-mission")
                assert v_dirty["passed"] is False
                assert any(f["checkId"] == "WORKTREE_CLEAN" for f in v_dirty["failures"]), v_dirty["failures"]
                st_dirty = gs.load_state("ver-mission")
                assert st_dirty["items"]["M-FAST"]["status"] == "VERIFIED"
                assert st_dirty["items"]["M-HEAVY"]["status"] == "VERIFIED"

                # 5. Commit cleanly -> wrapped_runner fingerprint changed (clean commit vs dirty), so re-run wrapped once then GATE_PASSED!
                _git_commit_all(wt, "land app fix")
                v_stale_wrap = gver.verify_mission("ver-mission")
                assert v_stale_wrap["passed"] is False
                assert any(f["reason"] == "missing_or_stale_wrapped_runner_receipt" for f in v_stale_wrap["failures"])

                rc_heavy2 = gver.run_check("ver-mission", "CHK-HEAVY")
                assert rc_heavy2["receipt"]["passed"] is True
                # Verify mission reuses wrapped_runner E3 receipt without re-executing eval/heavy.py
                with mock.patch.object(gver, "_execute_cmd_check", wraps=gver._execute_cmd_check) as spy_exec:
                    v_pass = gver.verify_mission("ver-mission")
                    assert v_pass["passed"] is True and v_pass["missionGateStatus"] == "GATE_PASSED", v_pass
                    assert v_pass["circuitBroken"] is False
                    # Only CHK-FAST executed fresh; CHK-HEAVY was reused!
                    called_ids = [call.args[0]["id"] for call in spy_exec.call_args_list]
                    assert called_ids == ["CHK-FAST"], called_ids

                # 6. Regression test: breaking src/app.py after VERIFIED marks M-FAST REGRESSED
                (wt / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
                v_reg = gver.verify_mission("ver-mission", item_ids=["M-FAST"], enforce_full_gate=False)
                assert v_reg["passed"] is False
                assert gs.load_state("ver-mission")["items"]["M-FAST"]["status"] == "REGRESSED"
    finally:
        server.shutdown()

    print("ALL GOVERNANCE VERIFIER TESTS PASSED (6/6)!")
    return 0


def test_governance_verifier_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
