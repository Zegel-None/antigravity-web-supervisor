---
name: web-supervisor-governance
description: Enforce deterministic plan contracts, governance ledger boundaries, shorthand state tags, and gate rejection recovery for antigravity-web-supervisor v1.4.1. Use ONLY when a task binds a governance contract containing GOVERNANCE_ANCHOR, missionId, web_governance, GOV-GATE REJECTED, or protectedAssets read-only test redlines.
---

# web-supervisor-governance

Compact governance contract and state-reporting rules for `antigravity-web-supervisor` v1.4.1 deterministic missions.

## When to Use

- Task context includes `[GOVERNANCE_ANCHOR`, `missionId`, `web_governance`, or `[GOV-GATE REJECTED`.
- Task specifies `protectedAssets`, SHA-256 locked test suites, or read-only evaluation redlines.
- Skip for open-ended sessions without an active governance contract.

## Steps

### 1. Respect Trust Boundaries

- **Ledger Isolation**: The authoritative ledger and hash manifest reside out-of-band on the host (`~/mcp-superassistant/governance/<missionId>/`). Do not read, alter, or write to the governance directory. Do not create `STATUS.md` in the business worktree (maintain only `HANDOFF.md` in the project directory).
- **Protected Test Assets**: `protectedAssets` (cross-repo regression tests, `eval/bench/gates.py`, `floors.json`, read-only corpora) are locked via SHA-256 with 0ms pre-check enforcement. Resolve test failures by fixing root causes in production code. When test framework updates are unavoidable, submit a Tier-2 change request first and wait for approval.
- **Branch and Blind-Set Safety**: Do not run `git push` or check out restricted branches such as `main`. Do not print or expose plaintext items from blind evaluation sets marked `redactOutput: true` (such as `holdout_150`).
- **Completion States**: Advance sub-items only to `SELF_REPORTED_DONE`. Promotion to `VERIFIED` or `GATE_PASSED` is performed exclusively by the host independent verifier (`governance_verifier` E3 empirical evidence).

### 2. Use Zero-Token Shorthand Directives

Place single-line unadorned plaintext directives (NOT inside backticks or code blocks; fields separated by `|`) at the end of a normal response so the background parser records progress without extra tool calls:

- **Declare sub-items self-tested complete**:
  `[[GOV_CLAIM_DONE: M-C1, M-C2]]`
- **Explain non-fatal drift alerts (5-45 minute timebox)**:
  `[[GOV_REBUT: fp=<fingerprint> | timebox=20 | exit=<verifiable_exit_condition> | reason=<concise_reason>]]`
- **Log Tier-1 mechanical adjustments (such as updating expectedPaths or adding unit checks)**:
  `[[GOV_CR_T1: target=<itemId> | type=<changeType> | paths=<optional_comma_paths> | reason=<concise_reason>]]`
- **When to call `web-supervisor.web_governance`**: Invoke the tool only to query full audit state or submit Tier-2 change requests involving `protectedAssets` or gates. Permitted browser actions are `get_status`, `claim_done`, `submit_cr`, and `rebut_alert` (`approve_cr`, `init_mission`, and `run_verifier` are host-only).

### 3. Handle `[GOV-GATE REJECTED]` Rework Loops

When `[[SUPERVISOR_DONE]]` is returned with a `[GOV-GATE REJECTED]` rework notice:

1. **Avoid Duplicate Submissions**: Do not dispute the rejection or resend `[[SUPERVISOR_DONE]]` without fixes (two consecutive identical failure signatures trigger a circuit-breaker stop).
2. **Fix Root Causes and Clean Worktree**: Inspect each item in `failures` (`ownerId / checkId / reason`), assign Build workers to resolve the underlying defects, and ensure changes are cleanly committed when `requireCleanForGate` is enabled.
3. **Prioritize Unblocked Work**: If an item awaits `CR-T2` approval, check `runnableItems` and schedule independent parallel items so the daily 16:00 Build quota window is used efficiently.
4. **Re-Test Before Closing**: Output `[[SUPERVISOR_DONE]]` again only after every failed check is resolved and verified.

## Gotchas

- Sending `[[SUPERVISOR_DONE]]` with uncommitted files while `requireCleanForGate` is enabled counts as a gate failure signature.
- Modifying any file under `protectedAssets` without an approved Tier-2 change request is blocked immediately at 0ms.
- Wrapping `[[GOV_...]]` directives inside backticks/code blocks, splitting across multiple lines, or omitting `|` separators between `key=value` fields prevents parser recognition.
