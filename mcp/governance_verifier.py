# -*- coding: utf-8 -*-
"""Independent E3 verification runner & DONE gate interceptor for web-supervisor governance.

Zero third-party dependencies. Key invariants enforced:
  - PYTHONDONTWRITEBYTECODE=1 + temp pytest cache_dir (zero contamination of protected repos)
  - exec_fresh vs wrapped_runner (zero redundant GPU double-runs)
  - redactOutput=True hides raw stdout/stderr from receipts, Audit Packets, and Nudges
  - worktreeFingerprint + itemScopeDigest binding (solves Dirty Worktree Paradox)
  - 2-strike Gate-Rejection Circuit Breaker (prevents infinite DONE -> reject loops)
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import governance_probe as gprobe
import governance_store as gs
import mode_state

CIRCUIT_BREAKER_THRESHOLD = 2


def _extract_json_path(obj: Any, dotted_path: str) -> tuple[bool, Any]:
    cur = obj
    for part in str(dotted_path or "").split("."):
        part = part.strip()
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _compare_op(actual: Any, op: str, expected: Any) -> bool:
    if op == "eq":
        if isinstance(actual, bool) != isinstance(expected, bool):
            return False
        return actual == expected
    if op == "ne":
        if isinstance(actual, bool) != isinstance(expected, bool):
            return True
        return actual != expected
    if isinstance(actual, bool) or isinstance(expected, bool):
        return False
    try:
        a = float(actual)
        e = float(expected)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(a) and math.isfinite(e)):
        return False
    if op == "lte":
        return a <= e
    if op == "lt":
        return a < e
    if op == "gte":
        return a >= e
    if op == "gt":
        return a > e
    return False


def _strip_outer_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
        return tok[1:-1]
    return tok


def _prepare_cmd_args(raw_cmd: list[str] | str, contract: dict[str, Any], temp_cache_dir: Path) -> list[str]:
    if isinstance(raw_cmd, list):
        argv = [gs.resolve_template(str(tok), contract) for tok in raw_cmd]
    else:
        resolved = gs.resolve_template(str(raw_cmd), contract)
        if os.name == "nt":
            argv = [_strip_outer_quotes(t) for t in shlex.split(resolved, posix=False)]
        else:
            argv = shlex.split(resolved, posix=True)

    # Inject temp cache_dir for pytest so protected repos never get .pytest_cache mutations
    is_pytest = any("pytest" in Path(tok).name.lower() or tok == "pytest" for tok in argv[:4])
    has_cache_dir = any("cache_dir=" in tok for tok in argv)
    if is_pytest and not has_cache_dir:
        argv = [*argv, "-o", f"cache_dir={temp_cache_dir}"]
    return argv


def _execute_cmd_check(
    chk: dict[str, Any],
    contract: dict[str, Any],
    *,
    logs_dir: Path,
    ev_id: str,
) -> dict[str, Any]:
    repo_root = gs.get_repo_path(contract, chk["repoKey"])
    cwd_rel = str(chk.get("cwdRel") or ".").strip()
    cwd = (repo_root / cwd_rel).resolve() if cwd_rel and cwd_rel != "." else repo_root

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k, v in (chk.get("env") or {}).items():
        env[str(k)] = gs.resolve_template(str(v), contract)

    timeout_sec = max(5, int(chk.get("timeoutSec") or 120))
    retries = max(0, int(chk.get("retrySolo") or 0))
    expect_regex = str(chk.get("expectRegex") or "")
    redact = bool(chk.get("redactOutput", False))

    attempts = 0
    last_rc = -1
    last_stdout = ""
    last_stderr = ""
    last_duration = 0.0
    passed = False
    fail_reason = ""
    argv_used: list[str] = []

    with tempfile.TemporaryDirectory(prefix="gov_pytest_cache_") as tmp_cache:
        argv_used = _prepare_cmd_args(chk["cmd"], contract, Path(tmp_cache))
        for attempt in range(retries + 1):
            attempts = attempt + 1
            t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    argv_used,
                    cwd=str(cwd),
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
                last_duration = round(time.monotonic() - t0, 3)
                last_rc = int(proc.returncode)
                last_stdout = proc.stdout or ""
                last_stderr = proc.stderr or ""
                if last_rc == 0:
                    if expect_regex:
                        combined = last_stdout + "\n" + last_stderr
                        if re.search(expect_regex, combined):
                            passed = True
                            fail_reason = ""
                            break
                        fail_reason = f"expect_regex_not_matched:{expect_regex}"
                    else:
                        passed = True
                        fail_reason = ""
                        break
                else:
                    fail_reason = f"nonzero_exit_code:{last_rc}"
            except subprocess.TimeoutExpired as exc:
                last_duration = round(time.monotonic() - t0, 3)
                last_rc = 124
                last_stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
                last_stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
                fail_reason = f"timeout_after_{timeout_sec}s"
            except Exception as exc:
                last_duration = round(time.monotonic() - t0, 3)
                last_rc = -1
                last_stderr = str(exc)
                fail_reason = f"exec_error:{exc}"

    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{ev_id}.log"
    full_log = f"=== CMD ===\n{argv_used}\n=== CWD ===\n{cwd}\n=== EXIT ===\n{last_rc}\n=== STDOUT ===\n{last_stdout}\n=== STDERR ===\n{last_stderr}\n"
    log_path.write_text(full_log, encoding="utf-8", newline="\n")
    log_sha = gs.sha256_file(log_path)

    return {
        "passed": passed,
        "exitCode": last_rc,
        "attempts": attempts,
        "durationSec": last_duration,
        "failReason": fail_reason,
        "envPreconditionFailed": False,
        "redactOutput": redact,
        "logPath": str(log_path),
        "logSha256": log_sha,
        "stdoutExcerpt": "[REDACTED: redactOutput=true]" if redact else last_stdout[-400:],
        "stderrExcerpt": "[REDACTED: redactOutput=true]" if redact else last_stderr[-400:],
    }


def _execute_http_check(chk: dict[str, Any]) -> dict[str, Any]:
    url = str(chk.get("url") or "").strip()
    timeout_sec = max(2, min(30, int(chk.get("timeoutSec") or 10)))
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", 200))
        data = json.loads(raw)
        found, actual = _extract_json_path(data, str(chk.get("jsonPath") or ""))
        op = str(chk.get("op") or "eq").strip().lower()
        expected = chk.get("expected")
        ok = status == 200 and found and _compare_op(actual, op, expected)
        return {
            "passed": ok,
            "exitCode": 0 if ok else 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": "" if ok else f"http_assertion_failed: actual={actual!r} {op} expected={expected!r}",
            "envPreconditionFailed": False,
            "redactOutput": bool(chk.get("redactOutput", False)),
            "actual": actual,
            "expected": expected,
            "stdoutExcerpt": "" if bool(chk.get("redactOutput", False)) else f"status={status} actual={actual!r}",
            "stderrExcerpt": "",
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "passed": False,
            "exitCode": 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": f"http_unreachable:{exc}",
            "envPreconditionFailed": True,
            "redactOutput": bool(chk.get("redactOutput", False)),
            "stdoutExcerpt": "",
            "stderrExcerpt": str(exc)[:300],
        }
    except Exception as exc:
        return {
            "passed": False,
            "exitCode": 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": f"http_parse_error:{exc}",
            "envPreconditionFailed": False,
            "redactOutput": bool(chk.get("redactOutput", False)),
            "stdoutExcerpt": "",
            "stderrExcerpt": str(exc)[:300],
        }


def _resolve_repo_file(contract: dict[str, Any], repo_key: str, raw_path: str) -> Path:
    resolved = gs.resolve_template(str(raw_path or "").strip(), contract)
    p = Path(resolved).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (gs.get_repo_path(contract, repo_key) / p).resolve()


def _latest_source_mtime(ws_root: Path, contract: dict[str, Any] | None = None) -> float:
    """Return latest mtime among source/script/expectedPaths files in worktree (excluding reports/cache)."""
    latest = 0.0
    for sub_dir in ("src", "scripts", "tests"):
        base = ws_root / sub_dir
        if not base.is_dir():
            continue
        for f in base.rglob("*"):
            if f.is_file() and not gs._matches_any_glob(f.relative_to(ws_root).as_posix(), gs.DEFAULT_EXCLUDE_GLOBS):
                try:
                    mt = f.stat().st_mtime
                    if mt > latest:
                        latest = mt
                except OSError:
                    pass
    if contract:
        exp_globs: list[str] = []
        for it in contract.get("items") or []:
            exp_globs.extend(it.get("expectedPaths") or [])
        for rel in gs.expand_asset_files(ws_root, exp_globs):
            if rel.startswith("reports/") or rel.startswith("docs/"):
                continue
            try:
                mt = (ws_root / rel).stat().st_mtime
                if mt > latest:
                    latest = mt
            except OSError:
                pass
    return latest


def _execute_metric_json_check(chk: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
    """Evaluate quantitative metric assertions & optional baseline regression bounds on a JSON report."""
    t0 = time.monotonic()
    rk = str(chk.get("repoKey") or contract["workspaceRepoKey"])
    report_path = _resolve_repo_file(contract, rk, str(chk.get("reportPath") or ""))
    if not report_path.exists():
        return {
            "passed": False,
            "exitCode": 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": f"metric_report_missing:{report_path.name}",
            "envPreconditionFailed": False,
            "redactOutput": True,
            "metricResults": [],
            "stdoutExcerpt": "",
            "stderrExcerpt": "",
        }
    if bool(chk.get("requireFresh", False)):
        ws_root = gs.get_repo_path(contract, contract["workspaceRepoKey"])
        latest_src = _latest_source_mtime(ws_root, contract)
        try:
            rep_mtime = report_path.stat().st_mtime
        except OSError:
            rep_mtime = 0.0
        if latest_src > 0.0 and rep_mtime + 1e-6 < latest_src:
            return {
                "passed": False,
                "exitCode": 1,
                "attempts": 1,
                "durationSec": round(time.monotonic() - t0, 3),
                "failReason": f"metric_report_stale_older_than_source:{report_path.name}",
                "envPreconditionFailed": False,
                "redactOutput": True,
                "metricResults": [],
                "stdoutExcerpt": "",
                "stderrExcerpt": "",
            }
    try:
        report_data = json.loads(report_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {
            "passed": False,
            "exitCode": 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": f"metric_report_parse_error:{exc}",
            "envPreconditionFailed": False,
            "redactOutput": True,
            "metricResults": [],
            "stdoutExcerpt": "",
            "stderrExcerpt": "",
        }

    baseline_data: dict[str, Any] | None = None
    raw_base = str(chk.get("baselinePath") or "").strip()
    if raw_base:
        base_path = _resolve_repo_file(contract, rk, raw_base)
        if not base_path.exists():
            return {
                "passed": False,
                "exitCode": 1,
                "attempts": 1,
                "durationSec": round(time.monotonic() - t0, 3),
                "failReason": f"metric_baseline_missing:{base_path.name}",
                "envPreconditionFailed": False,
                "redactOutput": True,
                "metricResults": [],
                "stdoutExcerpt": "",
                "stderrExcerpt": "",
            }
        try:
            baseline_data = json.loads(base_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return {
                "passed": False,
                "exitCode": 1,
                "attempts": 1,
                "durationSec": round(time.monotonic() - t0, 3),
                "failReason": f"metric_baseline_parse_error:{exc}",
                "envPreconditionFailed": False,
                "redactOutput": True,
                "metricResults": [],
                "stdoutExcerpt": "",
                "stderrExcerpt": "",
            }

    assertions = [r for r in (chk.get("assertions") or []) if isinstance(r, dict)]
    if not assertions:
        return {
            "passed": False,
            "exitCode": 1,
            "attempts": 1,
            "durationSec": round(time.monotonic() - t0, 3),
            "failReason": "metric_assertions_empty",
            "envPreconditionFailed": False,
            "redactOutput": True,
            "metricResults": [],
            "stdoutExcerpt": "",
            "stderrExcerpt": "",
        }
    metric_results: list[dict[str, Any]] = []
    failed_msgs: list[str] = []

    for rule in assertions:
        jp = str(rule.get("jsonPath") or "").strip()
        found, actual = _extract_json_path(report_data, jp)
        ok_rule = found
        reason = "" if found else f"missing_metric:{jp}"
        base_val: Any = None

        if ok_rule and "op" in rule and "expected" in rule:
            if not _compare_op(actual, str(rule["op"]).lower(), rule["expected"]):
                ok_rule = False
                reason = f"{jp}={actual!r} failed {rule['op']} {rule['expected']!r}"

        if ok_rule and baseline_data is not None and ("maxDrop" in rule or "maxIncrease" in rule):
            bfound, base_val = _extract_json_path(baseline_data, jp)
            if not bfound:
                ok_rule = False
                reason = f"missing_baseline_metric:{jp}"
            elif isinstance(actual, bool) or isinstance(base_val, bool):
                ok_rule = False
                reason = f"bool_not_numeric_baseline_compare:{jp}"
            else:
                try:
                    a_f = float(actual)
                    b_f = float(base_val)
                    if not (math.isfinite(a_f) and math.isfinite(b_f)):
                        ok_rule = False
                        reason = f"non_finite_metric_value:{jp}={actual!r},baseline={base_val!r}"
                    elif "maxDrop" in rule and a_f < (b_f - float(rule["maxDrop"])):
                        ok_rule = False
                        reason = f"{jp}={a_f} dropped > {rule['maxDrop']} vs baseline {b_f}"
                    elif "maxIncrease" in rule and a_f > (b_f + float(rule["maxIncrease"])):
                        ok_rule = False
                        reason = f"{jp}={a_f} increased > {rule['maxIncrease']} vs baseline {b_f}"
                except (TypeError, ValueError):
                    ok_rule = False
                    reason = f"non_numeric_baseline_compare:{jp}"

        metric_results.append(
            {
                "jsonPath": jp,
                "actual": actual,
                "baseline": base_val,
                "passed": ok_rule,
                "reason": reason,
            }
        )
        if not ok_rule:
            failed_msgs.append(reason)

    passed = len(failed_msgs) == 0
    return {
        "passed": passed,
        "exitCode": 0 if passed else 1,
        "attempts": 1,
        "durationSec": round(time.monotonic() - t0, 3),
        "failReason": "; ".join(failed_msgs[:4]),
        "envPreconditionFailed": False,
        "redactOutput": True,
        "reportPath": str(report_path),
        "reportSha256": gs.sha256_file(report_path),
        "metricResults": metric_results,
        "stdoutExcerpt": f"metrics_passed={sum(1 for m in metric_results if m['passed'])}/{len(metric_results)}",
        "stderrExcerpt": "",
    }


def _execute_check(
    chk: dict[str, Any],
    contract: dict[str, Any],
    *,
    logs_dir: Path,
    ev_id: str,
) -> dict[str, Any]:
    ctype = str(chk.get("type") or "cmd").lower()
    if ctype == "cmd":
        return _execute_cmd_check(chk, contract, logs_dir=logs_dir, ev_id=ev_id)
    if ctype == "http":
        return _execute_http_check(chk)
    if ctype == "metric_json":
        return _execute_metric_json_check(chk, contract)
    return {
        "passed": False,
        "exitCode": 1,
        "attempts": 1,
        "durationSec": 0.0,
        "failReason": f"unsupported_check_type:{ctype}",
        "envPreconditionFailed": False,
        "redactOutput": False,
        "stdoutExcerpt": "",
        "stderrExcerpt": "",
    }


def _find_check(contract: dict[str, Any], check_id: str) -> tuple[str, str, dict[str, Any]] | None:
    for it in contract.get("items") or []:
        for chk in it.get("acceptanceChecks") or []:
            if chk["id"] == check_id:
                return ("item", it["id"], chk)
    for rl in contract.get("hardRedLines") or []:
        if rl["id"] == check_id:
            return ("redline", rl["id"], rl)
    return None


def _find_valid_wrapped_receipt(
    mission_id: str,
    check_id: str,
    current_ws_fp: str,
) -> dict[str, Any] | None:
    """Find latest passing E3 receipt for a wrapped_runner check matching current worktree fingerprint."""
    ev_dir = gs._paths(mission_id)["evidenceDir"]
    if not ev_dir.exists():
        return None
    for f in sorted(ev_dir.glob("ev_*.json"), reverse=True):
        try:
            rec = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if (
            rec.get("checkId") == check_id
            and rec.get("trustLevel") == "E3"
            and rec.get("passed") is True
            and rec.get("worktreeFingerprint") == current_ws_fp
        ):
            return rec
    return None


def run_check(
    mission_id: str,
    check_id: str,
    *,
    actor: str = "verifier",
) -> dict[str, Any]:
    """Execute a single contract check (exec_fresh or wrapped_runner) and persist an E3 receipt."""
    paths = gs._paths(mission_id)
    with mode_state.advisory_file_lock(paths["verifierLock"], timeout_sec=10.0, stale_sec=3600.0, fail_on_timeout=True):
        contract = gs.load_contract(mission_id)
        found = _find_check(contract, check_id)
        if not found:
            return {"ok": False, "error": f"unknown_check_id:{check_id}"}
        kind, owner_id, chk = found
        ws_key = contract["workspaceRepoKey"]
        ws_root = gs.get_repo_path(contract, ws_key)
        ws_fp = gs.compute_worktree_fingerprint(ws_root, vcs=contract["repos"][ws_key]["vcs"])

        ev_id = gs.next_evidence_id(mission_id)
        res = _execute_check(chk, contract, logs_dir=paths["logsDir"], ev_id=ev_id)

        receipt = gs.save_evidence(
            mission_id,
            {
                "evidenceId": ev_id,
                "missionId": mission_id,
                "contractRevision": contract["contractRevision"],
                "kind": kind,
                "ownerId": owner_id,
                "checkId": check_id,
                "checkMode": chk.get("mode", "exec_fresh"),
                "trustLevel": "E3",
                "worktreeFingerprint": ws_fp["fingerprint"],
                "worktreeHead": ws_fp["head"],
                "worktreeClean": ws_fp["clean"],
                **res,
            },
        )
        gs.append_ledger_event(
            mission_id,
            actor=actor,
            event_type="CHECK_EXECUTED",
            item_id=owner_id if kind == "item" else "",
            evidence_id=ev_id,
            payload={
                "checkId": check_id,
                "passed": receipt["passed"],
                "failReason": receipt["failReason"],
                "worktreeFingerprint": ws_fp["fingerprint"][:12],
            },
        )
        return {"ok": True, "receipt": receipt}


def verify_mission(
    mission_id: str,
    *,
    item_ids: list[str] | None = None,
    enforce_full_gate: bool = True,
    telemetry_file: Path | None = None,
    actor: str = "verifier",
) -> dict[str, Any]:
    """Run independent verification across items & hard red lines, updating state & circuit breaker."""
    # First run tamper/branch probe
    probe_res = gprobe.run_probe(mission_id, telemetry_file=telemetry_file, shadow=False)
    paths = gs._paths(mission_id)

    with mode_state.advisory_file_lock(paths["verifierLock"], timeout_sec=10.0, stale_sec=3600.0, fail_on_timeout=True):
        contract = gs.load_contract(mission_id)
        initial_state = gs.load_state(mission_id)
        ws_key = contract["workspaceRepoKey"]
        ws_root = gs.get_repo_path(contract, ws_key)
        ws_fp = gs.compute_worktree_fingerprint(ws_root, vcs=contract["repos"][ws_key]["vcs"])

        failures: list[dict[str, Any]] = []
        env_precondition_failed = False

        if probe_res["severity"] == "critical":
            for r in probe_res["criticalReasons"]:
                failures.append({"ownerId": "MISSION", "checkId": "TAMPER_PROBE", "reason": r, "evidenceId": ""})

        target_set = set(item_ids) if item_ids else None
        # Collect results without holding state lock across long subprocess executions (prevents lost updates!)
        item_outcomes: dict[str, dict[str, Any]] = {}
        redline_outcomes: dict[str, dict[str, Any]] = {}

        for it in contract["items"]:
            iid = it["id"]
            if target_set is not None and iid not in target_set:
                continue
            if (initial_state["items"].get(iid) or {}).get("status") == "SUPERSEDED":
                continue

            item_checks = it.get("acceptanceChecks") or []
            if not item_checks:
                continue

            all_passed = True
            item_evs: list[str] = []
            check_results: dict[str, Any] = {}
            for chk in item_checks:
                cid = chk["id"]
                if chk["mode"] == "wrapped_runner":
                    cached = _find_valid_wrapped_receipt(mission_id, cid, ws_fp["fingerprint"])
                    if cached:
                        receipt = cached
                    else:
                        all_passed = False
                        failures.append(
                            {
                                "ownerId": iid,
                                "checkId": cid,
                                "reason": "missing_or_stale_wrapped_runner_receipt",
                                "evidenceId": "",
                            }
                        )
                        check_results[cid] = {"passed": False, "reason": "missing_or_stale_wrapped_runner_receipt"}
                        continue
                else:
                    ev_id = gs.next_evidence_id(mission_id)
                    res = _execute_check(chk, contract, logs_dir=paths["logsDir"], ev_id=ev_id)
                    receipt = gs.save_evidence(
                        mission_id,
                        {
                            "evidenceId": ev_id,
                            "missionId": mission_id,
                            "contractRevision": contract["contractRevision"],
                            "kind": "item",
                            "ownerId": iid,
                            "checkId": cid,
                            "checkMode": chk["mode"],
                            "trustLevel": "E3",
                            "worktreeFingerprint": ws_fp["fingerprint"],
                            "worktreeHead": ws_fp["head"],
                            "worktreeClean": ws_fp["clean"],
                            **res,
                        },
                    )
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="CHECK_EXECUTED",
                        item_id=iid,
                        evidence_id=ev_id,
                        payload={"checkId": cid, "passed": receipt["passed"], "failReason": receipt["failReason"]},
                    )

                item_evs.append(receipt["evidenceId"])
                check_results[cid] = {
                    "passed": bool(receipt["passed"]),
                    "evidenceId": receipt["evidenceId"],
                    "reason": receipt.get("failReason") or "",
                }
                if not receipt["passed"]:
                    all_passed = False
                    if receipt.get("envPreconditionFailed"):
                        env_precondition_failed = True
                    failures.append(
                        {
                            "ownerId": iid,
                            "checkId": cid,
                            "reason": receipt.get("failReason") or "failed",
                            "evidenceId": receipt["evidenceId"],
                            "redactOutput": bool(receipt.get("redactOutput", False)),
                        }
                    )

            item_outcomes[iid] = {
                "allPassed": all_passed,
                "evs": item_evs,
                "checkResults": check_results,
                "scopeDigest": gs.compute_item_scope_digest(contract, it) if all_passed else "",
            }

        # Evaluate hard red lines when enforcing full gate
        if enforce_full_gate:
            for rl in contract.get("hardRedLines") or []:
                rl_id = rl["id"]
                if rl["mode"] == "wrapped_runner":
                    cached = _find_valid_wrapped_receipt(mission_id, rl_id, ws_fp["fingerprint"])
                    if cached:
                        receipt = cached
                    else:
                        failures.append(
                            {
                                "ownerId": "REDLINE",
                                "checkId": rl_id,
                                "reason": "missing_or_stale_wrapped_runner_receipt",
                                "evidenceId": "",
                            }
                        )
                        redline_outcomes[rl_id] = {"passed": False, "reason": "missing_or_stale_wrapped_runner_receipt"}
                        continue
                else:
                    ev_id = gs.next_evidence_id(mission_id)
                    res = _execute_check(rl, contract, logs_dir=paths["logsDir"], ev_id=ev_id)
                    receipt = gs.save_evidence(
                        mission_id,
                        {
                            "evidenceId": ev_id,
                            "missionId": mission_id,
                            "contractRevision": contract["contractRevision"],
                            "kind": "redline",
                            "ownerId": rl_id,
                            "checkId": rl_id,
                            "checkMode": rl["mode"],
                            "trustLevel": "E3",
                            "worktreeFingerprint": ws_fp["fingerprint"],
                            "worktreeHead": ws_fp["head"],
                            "worktreeClean": ws_fp["clean"],
                            **res,
                        },
                    )
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="CHECK_EXECUTED",
                        item_id="",
                        evidence_id=ev_id,
                        payload={
                            "kind": "redline",
                            "checkId": rl_id,
                            "passed": receipt["passed"],
                            "failReason": receipt["failReason"],
                        },
                    )
                redline_outcomes[rl_id] = {
                    "passed": bool(receipt["passed"]),
                    "evidenceId": receipt["evidenceId"],
                    "reason": receipt.get("failReason") or "",
                }
                if not receipt["passed"]:
                    if receipt.get("envPreconditionFailed"):
                        env_precondition_failed = True
                    failures.append(
                        {
                            "ownerId": "REDLINE",
                            "checkId": rl_id,
                            "reason": receipt.get("failReason") or "failed",
                            "evidenceId": receipt["evidenceId"],
                            "redactOutput": bool(receipt.get("redactOutput", False)),
                        }
                    )

        # Re-compute worktree fingerprint AFTER checks finish to prevent TOCTOU dirty/mutated worktree bypass (H6c)
        ws_fp_after = gs.compute_worktree_fingerprint(ws_root, vcs=contract["repos"][ws_key]["vcs"])
        worktree_mutated = ws_fp_after["fingerprint"] != ws_fp["fingerprint"]
        if worktree_mutated:
            failures.append(
                {
                    "ownerId": "MISSION",
                    "checkId": "WORKTREE_MUTATED_DURING_VERIFY",
                    "reason": f"worktree_fingerprint_changed_during_verification:{ws_fp['fingerprint'][:10]}->{ws_fp_after['fingerprint'][:10]}",
                    "evidenceId": "",
                }
            )
        if enforce_full_gate and contract.get("requireCleanForGate", True) and not ws_fp_after["clean"]:
            failures.append(
                {
                    "ownerId": "MISSION",
                    "checkId": "WORKTREE_CLEAN",
                    "reason": f"worktree_not_clean:{len(ws_fp_after['changedPaths'])}_uncommitted_paths",
                    "evidenceId": "",
                }
            )
        ws_fp = ws_fp_after

        # Merge verification transitions onto fresh state under strict state advisory lock (zero lost updates)
        contract_items_by_id = {it["id"]: it for it in contract["items"]}
        with gs.state_lock(mission_id):
            state = gs.load_state(mission_id)
            for iid, outc in item_outcomes.items():
                if iid not in state["items"]:
                    continue
                ist = state["items"][iid]
                ist["lastCheckResults"].update(outc["checkResults"])
                prev_status = ist["status"]
                if outc["allPassed"] and probe_res["severity"] != "critical" and not worktree_mutated:
                    ist["status"] = "VERIFIED"
                    ist["evidenceIds"] = sorted(set([*(ist.get("evidenceIds") or []), *outc["evs"]]))
                    ist["verifiedFingerprint"] = ws_fp["fingerprint"]
                    ist["verifiedScopeDigest"] = outc["scopeDigest"]
                    ist["verifiedAt"] = gs.utc_now_iso()
                    state["driftScore"] = max(0, int(state.get("driftScore") or 0) - 25)
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="ITEM_VERIFIED",
                        item_id=iid,
                        evidence_id=outc["evs"][-1] if outc["evs"] else "",
                        payload={"worktreeFingerprint": ws_fp["fingerprint"][:12]},
                    )
                elif not outc["allPassed"] and prev_status in ("VERIFIED", "STALE"):
                    ist["status"] = "REGRESSED"
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="ITEM_MARKED_REGRESSED",
                        item_id=iid,
                        payload={"prevStatus": prev_status},
                    )

            state["redLineResults"].update(redline_outcomes)

            if enforce_full_gate:
                # Hard invariant: no protected asset may remain unlocked when granting GATE_PASSED
                unrelocked = sorted((state.get("unlockedProtectedAssets") or {}).keys())
                if unrelocked:
                    failures.append(
                        {
                            "ownerId": "MISSION",
                            "checkId": "UNRELOCKED_PROTECTED_ASSETS",
                            "reason": f"protected_assets_still_unlocked:{','.join(unrelocked)}",
                            "evidenceId": "",
                        }
                    )
                for iid, ist in state["items"].items():
                    if ist["status"] in ("VERIFIED", "SUPERSEDED"):
                        continue
                    # Non-P0 items without acceptanceChecks are valid per validate_contract;
                    # accept SELF_REPORTED_DONE so GATE_PASSED remains reachable (H6a).
                    c_item = contract_items_by_id.get(iid) or {}
                    has_checks = bool(c_item.get("acceptanceChecks"))
                    if not has_checks and str(c_item.get("priority") or "P1") != "P0" and ist["status"] == "SELF_REPORTED_DONE":
                        continue
                    if not any(f["ownerId"] == iid for f in failures):
                        failures.append(
                            {
                                "ownerId": iid,
                                "checkId": "ITEM_STATUS",
                                "reason": f"item_not_verified:{ist['status']}",
                                "evidenceId": "",
                            }
                        )

            passed_gate = len(failures) == 0
            if enforce_full_gate:
                if passed_gate:
                    state["missionGateStatus"] = "GATE_PASSED"
                    state["consecutiveGateRejections"] = 0
                    state["lastFailureSignature"] = ""
                    state["circuitBroken"] = False
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="DONE_GATE_PASSED",
                        payload={"worktreeFingerprint": ws_fp["fingerprint"][:12]},
                    )
                else:
                    fail_sig = gs.sha256_bytes(
                        gs.canonical_json_bytes(
                            sorted((f["ownerId"], f["checkId"], f["reason"]) for f in failures)
                        )
                    )[:16]
                    if fail_sig == state.get("lastFailureSignature"):
                        state["consecutiveGateRejections"] = int(state.get("consecutiveGateRejections") or 0) + 1
                    else:
                        state["consecutiveGateRejections"] = 1
                        state["lastFailureSignature"] = fail_sig

                    tripped = (
                        state["consecutiveGateRejections"] >= CIRCUIT_BREAKER_THRESHOLD
                        or env_precondition_failed
                    )
                    state["circuitBroken"] = tripped
                    if probe_res["severity"] == "critical":
                        state["missionGateStatus"] = "BLOCKED_TAMPER"
                    else:
                        state["missionGateStatus"] = "GATE_FAILED"
                    gs.append_ledger_event(
                        mission_id,
                        actor=actor,
                        event_type="DONE_GATE_REJECTED",
                        payload={
                            "failureCount": len(failures),
                            "failureSignature": fail_sig,
                            "consecutiveGateRejections": state["consecutiveGateRejections"],
                            "circuitBroken": tripped,
                            "envPreconditionFailed": env_precondition_failed,
                        },
                    )

            gs.save_state(mission_id, state)
            gs.render_status_markdown(mission_id)
            packet = gs.build_audit_packet(mission_id)

        return {
            "ok": True,
            "missionId": mission_id,
            "passed": passed_gate,
            "missionGateStatus": state["missionGateStatus"],
            "circuitBroken": bool(state.get("circuitBroken", False)),
            "consecutiveGateRejections": int(state.get("consecutiveGateRejections") or 0),
            "envPreconditionFailed": env_precondition_failed,
            "worktreeFingerprint": ws_fp["fingerprint"],
            "worktreeClean": ws_fp["clean"],
            "failures": failures,
            "auditPacket": packet,
        }
