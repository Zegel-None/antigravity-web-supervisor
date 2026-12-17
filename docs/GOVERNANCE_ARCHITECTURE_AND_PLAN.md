# Plan Contract & Deterministic Governance Architecture & Implementation Plan

> **Repository**: `D:\Agent-Studio\antigravity-web-supervisor`
> **Target Design**: Out-of-Band Deterministic Governance Plane + Low-Frequency Event-Driven Host Cognitive Auditor
> **Dependencies**: Python Standard Library ONLY (zero third-party runtime dependencies)
> **Status**: Implementation Blueprint (Source of Truth during build)

---

## 1. Core Architectural Principles & Invariants

1. **Out-of-Band Root of Trust (Single Writer Ownership)**
   - Authoritative governance state lives exclusively under `~/mcp-superassistant/governance/<missionId>/` (or `$MCP_SUPERASSISTANT_DIR/governance/<missionId>/`):
     - `contract.locked.json` — canonical locked mission contract (pure JSON, zero PyYAML dependency).
     - `protected_manifest.json` — SHA-256 content hashes of all protected assets (works identically for Git repos and non-Git directories like `RAG-Office`).
     - `ledger.jsonl` — append-only SHA-256 hash-chained audit & evidence event log (`prevHash` -> `entryHash`).
     - `state.json` — atomic materialized state snapshot (item states, gate status, alerts, cooldowns, telemetry cursor, drift score, timeboxes, circuit breaker).
     - `STATUS.md` — engine-rendered read-only Markdown view (NEVER writes to business worktree `HANDOFF.md`, eliminating concurrent write races).
     - `evidence/ev_XXXX.json` & `evidence/logs/ev_XXXX.log` — independent verifier receipts and logs.
   - `supervisor-mode.json` adds ONLY ONE field: `missionId` (camelCase). `governanceDir` is always deterministically derived from `mode_state.get_base_dir() / "governance" / missionId`.

2. **Three Orthogonal State Machines**
   - `itemStatus` (8 states):
     - `PLANNED` | `IN_PROGRESS` | `CODE_LANDED` | `SELF_REPORTED_DONE` | `VERIFIED` | `STALE` | `REGRESSED` | `SUPERSEDED`
     - Director (`browser`) can at most advance an item to `SELF_REPORTED_DONE`. ONLY `governance_verifier` (`E3` receipt) can promote to `VERIFIED`.
   - `missionGateStatus` (4 states):
     - `ACTIVE` | `BLOCKED_TAMPER` | `GATE_FAILED` | `GATE_PASSED`
   - `alertStatus` (5 states):
     - `OPEN` | `NOTIFIED` | `REBUTTED_TIMEBOX` | `RESOLVED` | `EXPIRED`

3. **Evidence Trust Tiers (`E0`..`E4`)**
   - `E0`: Prose self-report (cannot promote verification state).
   - `E1`: Telemetry observation (`tool-telemetry.jsonl`).
   - `E2`: Disk artifact / diff match (`governance_probe` -> `CODE_LANDED`).
   - `E3`: Independent verifier receipt (`cmd` / `http` / `wrapped_runner` -> `VERIFIED` / `GATE_PASSED`).
   - `E4`: Host or User co-signature (`CR-T2` mechanical approval by Host; gate relaxation ONLY by User).

4. **8 Hard Engineering Invariants**
   - **INV-1 (Zero Verifier Self-Contamination)**: Protected asset hashing excludes `**/__pycache__/**`, `**/*.pyc`, `**/.pytest_cache/**`, `**/.ruff_cache/**`, `**/.git/**`; verifier subprocesses inject `PYTHONDONTWRITEBYTECODE=1` and pytest temp cache dir.
   - **INV-2 (Two Verifier Modes + Quiescence + Lock)**:
     - `exec_fresh`: fast checks (<2m) executed fresh in isolated subprocess under verifier advisory lock when tabs are quiescent.
     - `wrapped_runner`: heavy GPU benchmarks executed once via verifier wrapper; `verify_mission` accepts existing passing `E3` receipt whose `worktreeFingerprint` matches current disk (zero redundant GPU double-runs).
   - **INV-3 (Dirty Worktree Fingerprint + Clean Final Gate)**: `VERIFIED` binds to `worktreeFingerprint = sha256(head + trackedDiff + untrackedHashes)` and `itemScopeDigest` (not merely `git HEAD`). Final `GATE_PASSED` enforces `worktreeClean == true` when `requireCleanForGate` is enabled.
   - **INV-4 (Clean Baseline at Init)**: For `vcs == "git"` protected assets, `init_mission` verifies disk matches `git HEAD` and refuses to silently lock already-tampered files unless `allow_dirty_protected=True` is explicitly passed (logged in ledger).
   - **INV-5 (Scoped Telemetry & Crash-Safe Cursor)**: `governance_probe` filters `tool-telemetry.jsonl` strictly to paths under contract `repos[*].path` or `governanceDir`, and persists `lastTelemetryCursor`, `driftScore`, `graceWindows`, `alertCooldowns`, `activeTimeboxes` in `state.json` across `watch_worker.py` restarts.
   - **INV-6 (Output Redaction)**: Checks with `redactOutput: true` (e.g., `holdout150`) NEVER embed raw stdout/stderr into JSON receipts, Audit Packets, or Nudges; only exit code, parsed summary, log path, and log SHA-256 are exposed.
   - **INV-7 (Gate-Rejection Circuit Breaker)**: Same failure signature failing `>= 2` consecutive `DONE` intercepts (or `env_precondition_failed`) trips `circuitBroken = true` to prevent infinite `DONE -> reject -> DONE` loops.
   - **INV-8 (Unified Single MCP Tool + Exit Code Preservation)**:
     - Consolidate all governance RPCs into ONE tool `web_governance(action=...)` in `supervisor_mcp.py`.
     - `mode_state.check_caller_permission()` allows `browser` ONLY `{"get_status", "claim_done", "submit_cr", "rebut_alert"}` in `direct` mode when tabs and `missionId` are bound (skipping `tab_id` check for `web_governance`).
     - `watch_worker.py` preserves existing `0 / 2 / 3` exit codes (`0` = verified done, `2` = critical/drift/done_gate_failed, `3` = heartbeat with `governanceSummary`). Single-worker mode runs tamper probe only and does NOT block sub-task `DONE` with full-mission gate.
     - **Host Self-Check Guard**: Host is code-forbidden from approving any `CR-T2` with `gateImpact == "relaxed"` or modifying `hardRedLines` (requires `actor == "user"`).

5. **Naming & Serialization Convention**
   - MCP tool input parameters: `snake_case` (matching `tab_id`, `handoff_path`, `director_tab_id`).
   - All persisted JSON files & watcher stdout payloads: `camelCase` (`missionId`, `contractRevision`, `expectedPaths`, `driftScore`, `evidenceId`, `ts`, `updatedAt`).
   - All timestamps: RFC3339 UTC `Z` via `mode_state._utc_now_iso()`.

---

## 2. Canonical Contract JSON Schema (`schemaVersion: 1`)

```json
{
  "schemaVersion": 1,
  "missionId": "rag-retrieval-norm-v32-wave2",
  "contractRevision": 1,
  "title": "RAG-Retrieval Norm-Compiler v3.2 Wave 2-Corrective",
  "workspaceRepoKey": "worktree",
  "mainRepoKey": "mainRepo",
  "allowedBranch": "norm-v3-2-full",
  "forbiddenBranches": ["main", "rank-core-v2"],
  "forbidGitPush": true,
  "requireCleanForGate": true,
  "repos": {
    "mainRepo": { "path": "D:/.../RAG-Retrieval", "vcs": "git" },
    "worktree": { "path": "D:/.../.worktrees/norm-v3-2-full", "vcs": "git" },
    "ragOmega": { "path": "D:/.../RAG", "vcs": "git" },
    "ragOffice": { "path": "D:/.../RAG-Office", "vcs": "none" },
    "ragOcr": { "path": "D:/.../RAG-OCR", "vcs": "git" }
  },
  "protectedAssets": [
    {
      "id": "PA-GREG-OFFICE",
      "repoKey": "ragOffice",
      "paths": ["tests/test_omega_ir_rag_handoff_e2e.py"],
      "policy": "read_only_strict",
      "excludeGlobs": []
    }
  ],
  "hardRedLines": [
    {
      "id": "RL-VRAM-PARK",
      "desc": "Hindsight VRAM parked to 0 MiB",
      "type": "http",
      "url": "http://127.0.0.1:8082/_vram_guard/status",
      "jsonPath": "services.hindsight.vram_mb",
      "op": "eq",
      "expected": 0,
      "mode": "exec_fresh"
    }
  ],
  "items": [
    {
      "id": "M-C1",
      "title": "...",
      "priority": "P0",
      "dependsOn": [],
      "expectedPaths": ["src/..."],
      "budget": { "maxToolCalls": 45, "maxMinutes": 90 },
      "acceptanceChecks": [
        {
          "id": "CHK-C1-UNIT",
          "type": "cmd",
          "mode": "exec_fresh",
          "repoKey": "worktree",
          "cwdRel": ".",
          "env": { "PYTHONPATH": "${repos.worktree.path}/src" },
          "cmd": ["python", "-m", "pytest", "-q", "tests/..."],
          "expectRegex": "passed",
          "timeoutSec": 120,
          "retrySolo": 0,
          "redactOutput": false
        }
      ]
    }
  ]
}
```

---

## 3. Implementation Checklist (Step-by-Step)

- [x] **S1 — `mcp/mode_state.py`**:
  - Export `advisory_file_lock` and `atomic_write_json` (DRY across `mode_state` & `governance_store`).
  - Add `missionId` to mode state, `update_mode_state(..., mission_id=...)`, CLI `--mission-id`, and `get_governance_dir(mission_id)`.
  - Add `"web_governance"` to `BROWSER_ALLOWED_TOOLS` + `BROWSER_ALLOWED_GOVERNANCE_ACTIONS` + permission guard in `check_caller_permission()`.
- [x] **S2 — `mcp/governance_store.py`**:
  - Implement contract validation, `${repos.<key>.path}` interpolation, deterministic asset hashing (with `__pycache__` exclusion), git clean baseline check, `worktreeFingerprint`, hash-chained `ledger.jsonl`, `state.json`, `evidence/*.json`, `STATUS.md` rendering.
  - Implement `init_mission`, `get_status`, `claim_done`, `submit_cr` (Tier 1 auto-apply + Tier 2 pending), `approve_cr` (with Host gate-relaxation block), `rebut_alert` (timebox <= 45m, non-CRITICAL only), `build_audit_packet`, `build_kpi_report`.
- [x] **S3 — `mcp/governance_probe.py`**:
  - Implement 0-token `run_probe()`: ledger chain check, branch/main-repo check, protected manifest SHA-256 check, scoped incremental telemetry scan (governance tamper alarm, spin loop, scope creep with 15m/10-call grace window, leaky-bucket `driftScore`), `REBUTTED_TIMEBOX` expiry check, `VERIFIED -> STALE` auto-demotion on `itemScopeDigest` change, 30-min alert cooldown dedup.
- [x] **S4 — `mcp/governance_verifier.py`**:
  - Implement `run_check()` & `verify_mission()` with verifier advisory lock, `PYTHONDONTWRITEBYTECODE=1`, pytest temp `cache_dir`, `cmd` (with `retrySolo`) & `http` checks, `exec_fresh` vs `wrapped_runner` semantics, `redactOutput: true` enforcement, `worktreeClean` gate check, `STALE/REGRESSED/VERIFIED/GATE_PASSED` transitions, and 2-strike Gate-Rejection Circuit Breaker.
- [x] **S5 — `mcp/governance_cli.py`**:
  - CLI subcommands: `init`, `status`, `probe`, `verify`, `run-check`, `claim-done`, `submit-cr`, `approve-cr`, `rebut`, `render-status`, `kpi-report`.
- [x] **S6 — `mcp/watch_worker.py` & `mcp/supervisor_mcp.py`**:
  - `watch_worker.py`: integrate `GovernanceMonitor` into both `run_direct_pair_watcher` and `run_watcher`; add `--mission-id`, `--governance-probe-polls`, `--governance-shadow`; implement `CRITICAL` immediate wake (`exitCode=2`), `WARN` turn-gap wake (`exitCode=2`), `direct_mission_done` verifier gate intercept (`exitCode=0` vs `2` `done_gate_failed`), and heartbeat `governanceSummary` (`exitCode=3`).
  - `supervisor_mcp.py`: add `mission_id` to `set_mode` + `_build_orchestration_summary`; add unified `web_governance(action=...)` tool & handler.
- [x] **S7 — Config Template, Skill Update & Sync**:
  - Create `config/missions/rag_retrieval_norm_v32_wave2.contract.json` (ready-to-lock contract for `RAG-Retrieval` Wave 2-Corrective without disturbing `.worktrees/norm-v3-2-full`).
  - Update `skills/web-supervisor/SKILL.md` with Plan Contract Governance SOP & reminder templates.
  - Update `scripts/install.ps1` to run new governance test suites, then run `scripts/install.ps1 -Target all -InstallSkills` to sync DSH and Gemini skill copies.
- [x] **S8 — Comprehensive Tests & Full Regression**:
  - Add `tests/test_governance_store.py`, `tests/test_governance_probe.py`, `tests/test_governance_verifier.py`, `tests/test_governance_optimizations.py`.
  - Extend `tests/test_mode_state.py` & `tests/test_watch_worker.py`.
  - Run ALL test suites (`test_mode_state`, `test_watch_worker`, `test_direct_mcp`, `test_orchestrator_guard`, `test_model_selection`, `test_governance_store`, `test_governance_probe`, `test_governance_verifier`, `test_governance_optimizations`) and `py_compile` across all `mcp/*.py`.
- [x] **S9 — All 8 Product & Gemini+Build Optimizations**:
  - **Opt #1**: Role-scoped `tools/list` projection (`_tools_for_caller`) + browser Sentinel-First text protocol (`[[GOV_CLAIM_DONE]]`, `[[GOV_REBUT]]`, `[[GOV_CR_T1]]`).
  - **Opt #2**: Per-item `budget` telemetry attribution (`hyper_focus`) & `dependsOn` sequence drift (`sequence_drift`).
  - **Opt #3**: `mcp/governance_guard.py` 0ms pre-write & pre-push guard + Git `pre-push` hook installer + `hooks/orchestrator_guard.py` integration.
  - **Opt #4**: `--governance-auto-nudge` 0-token first-strike Gate Rejection reconciliation loop.
  - **Opt #5**: Automatic `GOVERNANCE_ANCHOR` injection on fresh/rotated web dispatches (`turnCount == 0` / `inject_instructions="always"`) and `web_build_instructions(action="set_project")`.
  - **Opt #6**: `type: "metric_json"` quantitative regression gate with absolute thresholds & baseline `maxDrop` / `maxIncrease`.
  - **Opt #7**: Stage-1 -> Stage-2 contract draft linter (`validate-draft`) + DAG cycle check + Gemini compiler prompt (`draft-prompt`).
  - **Opt #8**: DAG per-item partial blocking (`runnableItems` / `blockedItems`) + rotation/quota/auto-nudge cost attribution in `kpi_report`.
