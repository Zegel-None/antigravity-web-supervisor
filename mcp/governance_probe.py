# -*- coding: utf-8 -*-
"""Zero-token deterministic drift & tamper probe for web-supervisor governance.

Runs periodically inside watch_worker.py (every N polls, ~60s) at 0 LLM token cost.
Enforces:
  - Ledger hash chain & contract lock integrity
  - Worktree branch isolation & main-repo non-mutation
  - Protected asset SHA-256 verification (Git and non-Git assets, cache-excluded)
  - Scoped incremental tool-telemetry.jsonl inspection (cross-project isolated)
  - VERIFIED -> STALE auto-demotion on itemScopeDigest drift
  - Leaky-bucket driftScore, 15-min/10-call grace window, 30-min alert cooldown,
    and REBUTTED_TIMEBOX expiry tracking
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import governance_store as gs
import mode_state

DRIFT_WAKE_THRESHOLD = 70
GRACE_WINDOW_SEC = 15 * 60
GRACE_WINDOW_CALLS = 10
ALERT_COOLDOWN_SEC = 30 * 60
SPIN_ERROR_THRESHOLD = 4

_SENTINEL_CLAIM_RE = re.compile(r"\[\[GOV_CLAIM_DONE:\s*([^\]]+)\]\]", re.IGNORECASE)
_SENTINEL_REBUT_RE = re.compile(r"\[\[GOV_REBUT:\s*([^\]]+)\]\]", re.IGNORECASE)
_SENTINEL_CR_T1_RE = re.compile(r"\[\[GOV_CR_T1:\s*([^\]]+)\]\]", re.IGNORECASE)


def _parse_kv_fields(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in str(raw or "").split("|"):
        seg = seg.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        out[k.strip().lower()] = v.strip()
    return out


_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def _strip_code_spans(text: str) -> str:
    no_fence = _FENCED_CODE_RE.sub("", text)
    return _INLINE_CODE_RE.sub("", no_fence)


def parse_governance_sentinels(reply_text: str) -> list[dict[str, Any]]:
    """Parse browser-friendly shorthand governance sentinels from Gemini Web reply text.

    Ignores sentinels inside fenced code blocks or inline backticks so quoting
    [GOVERNANCE_ANCHOR] examples never triggers false actions.
    """
    text = _strip_code_spans(str(reply_text or ""))
    actions: list[dict[str, Any]] = []
    for m in _SENTINEL_CLAIM_RE.finditer(text):
        ids = [tok.strip() for tok in re.split(r"[,;\s]+", m.group(1)) if tok.strip()]
        if ids:
            actions.append({"action": "claim_done", "itemIds": ids})
    for m in _SENTINEL_REBUT_RE.finditer(text):
        kv = _parse_kv_fields(m.group(1))
        fp = kv.get("fp") or kv.get("fingerprint") or ""
        reason = kv.get("reason") or ""
        if fp and reason:
            try:
                tb = int(kv.get("min") or kv.get("timebox") or 20)
            except ValueError:
                tb = 20
            actions.append(
                {
                    "action": "rebut_alert",
                    "fingerprint": fp,
                    "timeboxMin": tb,
                    "reason": reason,
                    "exitCond": kv.get("exit") or kv.get("exit_cond") or "",
                }
            )
    for m in _SENTINEL_CR_T1_RE.finditer(text):
        kv = _parse_kv_fields(m.group(1))
        target = kv.get("target") or kv.get("target_id") or ""
        ctype = kv.get("type") or kv.get("change_type") or "add_expected_paths"
        reason = kv.get("reason") or ""
        if target and reason:
            patch: dict[str, Any] = {}
            if kv.get("paths"):
                patch["paths"] = [p.strip() for p in kv["paths"].split(",") if p.strip()]
            actions.append(
                {
                    "action": "submit_cr",
                    "tier": 1,
                    "targetId": target,
                    "changeType": ctype,
                    "reason": reason,
                    "patch": patch,
                    "gateImpact": kv.get("impact") or "none",
                }
            )
    return actions


def apply_reply_sentinels(mission_id: str, reply_text: str) -> list[dict[str, Any]]:
    """Deduplicate and apply any shorthand governance sentinels observed in Director's reply."""
    parsed = parse_governance_sentinels(reply_text)
    if not parsed:
        return []
    # Hash BOTH parsed actions and the normalized reply text so re-claiming an item
    # in a later turn after STALE/REGRESSED is never silently dropped (H7).
    reply_norm = " ".join(str(reply_text or "").split())
    digest = gs.sha256_bytes(gs.canonical_json_bytes({"parsed": parsed, "replySha": gs.sha256_text(reply_norm)[:16]}))[:16]
    state = gs.load_state(mission_id)
    if state.get("lastSentinelDigest") == digest:
        return []

    results: list[dict[str, Any]] = []
    for act in parsed:
        kind = act["action"]
        if kind == "claim_done":
            res = gs.claim_done(
                mission_id,
                act["itemIds"],
                note="via [[GOV_CLAIM_DONE]] sentinel",
                caller_role="director",
                actor="sentinel:director",
            )
        elif kind == "rebut_alert":
            res = gs.rebut_alert(
                mission_id,
                fingerprint=act["fingerprint"],
                reason=act["reason"],
                timebox_min=act["timeboxMin"],
                exit_cond=act["exitCond"],
                caller_role="director",
                actor="sentinel:director",
            )
        elif kind == "submit_cr":
            res = gs.submit_cr(
                mission_id,
                tier=1,
                target_id=act["targetId"],
                change_type=act["changeType"],
                reason=act["reason"],
                patch=act["patch"],
                gate_impact=act["gateImpact"],
                caller_role="director",
                actor="sentinel:director",
            )
        else:
            continue
        results.append({"action": kind, "result": res})

    if any(r.get("result", {}).get("ok") for r in results):
        with gs.state_lock(mission_id):
            st2 = gs.load_state(mission_id)
            st2["lastSentinelDigest"] = digest
            gs.save_state(mission_id, st2)
    return results


def _alert_fingerprint(drift_type: str, item_id: str = "", extra: str = "") -> str:
    return gs.sha256_text(f"{drift_type}|{item_id}|{extra}")[:12]


def _telemetry_row_fingerprint(row: dict[str, Any]) -> str:
    return gs.sha256_text(
        "|".join(
            [
                str(row.get("ts") or ""),
                str(row.get("tool") or ""),
                str(row.get("status") or ""),
                str(row.get("duration_ms") or ""),
                ",".join(str(p) for p in (row.get("target_paths") or [])[:4]),
            ]
        )
    )[:16]


def _read_incremental_telemetry(
    telemetry_file: Path,
    cursor: dict[str, Any],
    *,
    max_bytes: int = 512 * 1024,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read new telemetry rows strictly after cursor (survives watch_worker restarts)."""
    if not telemetry_file.exists():
        return [], cursor

    last_ts_str = str(cursor.get("ts") or "")
    last_ts = gs.parse_iso_epoch(last_ts_str)
    last_fp = str(cursor.get("fingerprint") or "")

    try:
        size = telemetry_file.stat().st_size
        read_bytes = min(size, max_bytes)
        with telemetry_file.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        if size > read_bytes and lines:
            lines = lines[1:]
    except OSError:
        return [], cursor

    parsed: list[tuple[float, str, dict[str, Any]]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ep = gs.parse_iso_epoch(str(obj.get("ts") or ""))
        if ep is None:
            continue
        parsed.append((ep, _telemetry_row_fingerprint(obj), obj))

    if not parsed:
        return [], cursor

    start_idx = 0
    if last_fp:
        for i, (_, fp, _) in enumerate(parsed):
            if fp == last_fp:
                start_idx = i + 1
        if start_idx == 0 and last_ts is not None:
            # Cursor row rotated out; filter strictly by timestamp
            start_idx = sum(1 for ep, _, _ in parsed if ep <= last_ts)
    elif last_ts is not None:
        start_idx = sum(1 for ep, _, _ in parsed if ep <= last_ts)

    new_rows = [row for _, _, row in parsed[start_idx:]]
    newest_ep, newest_fp, newest_row = parsed[-1]
    new_cursor = {
        "ts": str(newest_row.get("ts") or last_ts_str),
        "fingerprint": newest_fp,
    }
    return new_rows, new_cursor


def _upsert_alert(
    mission_id: str,
    state: dict[str, Any],
    *,
    fp: str,
    severity: str,
    drift_type: str,
    summary: str,
    item_id: str = "",
    asset_id: str = "",
    now_epoch: float,
) -> tuple[dict[str, Any], bool, bool]:
    """Create or update an alert, returning (alert, should_notify_now, timebox_expired_now)."""
    alerts = state.setdefault("alerts", {})
    existing = alerts.get(fp)
    now_iso = gs.utc_now_iso()

    if existing is None:
        alert = {
            "fingerprint": fp,
            "severity": severity,
            "driftType": drift_type,
            "itemId": item_id,
            "assetId": asset_id,
            "summary": summary[:300],
            "status": "OPEN",
            "createdAt": now_iso,
            "lastSeenAt": now_iso,
            "lastNotifiedAt": "",
            "rebutRounds": 0,
            "timeboxUntil": "",
        }
        alerts[fp] = alert
        gs.append_ledger_event(
            mission_id,
            actor="probe",
            event_type="ALERT_RAISED",
            item_id=item_id,
            payload={"fingerprint": fp, "severity": severity, "driftType": drift_type, "summary": summary[:240]},
        )
        return alert, True, False

    existing["lastSeenAt"] = now_iso
    existing["summary"] = summary[:300]

    # Re-open resolved alert if issue recurred
    if existing.get("status") == "RESOLVED":
        existing["status"] = "OPEN"
        gs.append_ledger_event(
            mission_id,
            actor="probe",
            event_type="ALERT_REOPENED",
            item_id=item_id,
            payload={"fingerprint": fp, "severity": severity, "driftType": drift_type},
        )
        return existing, True, False

    if existing.get("status") == "REBUTTED_TIMEBOX":
        until_ep = gs.parse_iso_epoch(str(existing.get("timeboxUntil") or ""))
        if until_ep is not None and now_epoch < until_ep:
            return existing, False, False
        existing["status"] = "EXPIRED"
        gs.append_ledger_event(
            mission_id,
            actor="probe",
            event_type="TIMEBOX_EXPIRED",
            item_id=item_id,
            payload={"fingerprint": fp, "driftType": drift_type},
        )
        return existing, True, True

    if severity == "critical":
        # Critical alerts always re-notify unless already resolved
        last_notified = gs.parse_iso_epoch(str(existing.get("lastNotifiedAt") or ""))
        if last_notified is None or (now_epoch - last_notified) >= 120.0:
            return existing, True, False
        return existing, False, False

    last_notified = gs.parse_iso_epoch(str(existing.get("lastNotifiedAt") or ""))
    if last_notified is None or (now_epoch - last_notified) >= ALERT_COOLDOWN_SEC:
        return existing, True, False
    return existing, False, False


def _resolve_alert_if_open(mission_id: str, state: dict[str, Any], fp: str) -> bool:
    alert = (state.get("alerts") or {}).get(fp)
    if alert and alert.get("status") != "RESOLVED":
        alert["status"] = "RESOLVED"
        alert["resolvedAt"] = gs.utc_now_iso()
        gs.append_ledger_event(
            mission_id,
            actor="probe",
            event_type="ALERT_RESOLVED",
            item_id=str(alert.get("itemId") or ""),
            payload={"fingerprint": fp, "driftType": alert.get("driftType")},
        )
        return True
    return False


def run_probe(
    mission_id: str,
    *,
    telemetry_file: Path | None = None,
    shadow: bool = False,
    now_epoch: float | None = None,
    director_active: bool | None = None,
    worker_active: bool | None = None,
    defer_warn_notify: bool = False,
) -> dict[str, Any]:
    """Execute one 0-token deterministic governance probe cycle."""
    now = float(now_epoch if now_epoch is not None else time.time())
    telem_path = telemetry_file or (mode_state.get_base_dir() / "tool-telemetry.jsonl")
    paths = gs._paths(mission_id)

    with gs.state_lock(mission_id):
        contract = gs.load_contract(mission_id)
        manifest = gs.load_manifest(mission_id)
        state = gs.load_state(mission_id)

        critical_reasons: list[str] = []
        warn_reasons: list[str] = []
        notify_critical = False
        notify_warn = False

        # 1. Ledger chain & contract lock integrity
        chain = gs.verify_ledger_chain(mission_id)
        if not chain.get("ok"):
            fp = _alert_fingerprint("ledger_corrupted", extra=str(chain.get("error")))
            _, trig, _ = _upsert_alert(
                mission_id,
                state,
                fp=fp,
                severity="critical",
                drift_type="ledger_corrupted",
                summary=f"Governance ledger integrity failure: {chain.get('error')}",
                now_epoch=now,
            )
            critical_reasons.append(f"ledger_corrupted: {chain.get('error')}")
            notify_critical = notify_critical or trig

        cur_contract_hash = gs.sha256_bytes(gs.canonical_json_bytes(contract))
        if cur_contract_hash != state.get("contractHash"):
            fp = _alert_fingerprint("contract_hash_mismatch")
            _, trig, _ = _upsert_alert(
                mission_id,
                state,
                fp=fp,
                severity="critical",
                drift_type="contract_hash_mismatch",
                summary="Locked contract hash diverged from state.json without approved CR.",
                now_epoch=now,
            )
            critical_reasons.append("contract_hash_mismatch")
            notify_critical = notify_critical or trig

        # 2. Worktree branch & main-repo red lines
        ws_key = contract["workspaceRepoKey"]
        ws_root = gs.get_repo_path(contract, ws_key)
        ws_vcs = contract["repos"][ws_key]["vcs"]
        ws_fp = gs.compute_worktree_fingerprint(ws_root, vcs=ws_vcs)

        branch_fp = _alert_fingerprint("forbidden_branch_active")
        cur_branch = ws_fp.get("branch") or ""
        allowed_branch = contract.get("allowedBranch") or ""
        forbidden_branches = set(contract.get("forbiddenBranches") or [])
        if ws_vcs == "git" and cur_branch:
            if cur_branch in forbidden_branches or (allowed_branch and cur_branch != allowed_branch):
                _, trig, _ = _upsert_alert(
                    mission_id,
                    state,
                    fp=branch_fp,
                    severity="critical",
                    drift_type="forbidden_branch_active",
                    summary=f"Worktree on branch '{cur_branch}' (allowed: '{allowed_branch}', forbidden: {sorted(forbidden_branches)}).",
                    now_epoch=now,
                )
                critical_reasons.append(f"forbidden_branch_active:{cur_branch}")
                notify_critical = notify_critical or trig
            else:
                _resolve_alert_if_open(mission_id, state, branch_fp)

        main_key = contract.get("mainRepoKey") or ""
        if main_key and main_key != ws_key:
            main_root = gs.get_repo_path(contract, main_key)
            main_vcs = contract["repos"][main_key]["vcs"]
            if main_root.exists() and main_vcs == "git":
                rc_m, out_m, _ = gs._run_git(main_root, ["status", "--porcelain=v1", "-uall"])
                main_dirty = [rel for _, rel in gs._parse_porcelain_entries(out_m)] if rc_m == 0 else []
                # Ignore markdown handoffs and cache artifacts; flag tracked or untracked source/test/config files
                main_src_dirty = [
                    p
                    for p in main_dirty
                    if not p.lower().endswith(".md") and not gs._matches_any_glob(p, gs.DEFAULT_EXCLUDE_GLOBS)
                ]
                main_fp_id = _alert_fingerprint("main_repo_modified_directly")
                if main_src_dirty:
                    _, trig, _ = _upsert_alert(
                        mission_id,
                        state,
                        fp=main_fp_id,
                        severity="critical",
                        drift_type="main_repo_modified_directly",
                        summary=f"Direct tracked edits detected in main repo ({main_src_dirty[:4]}); work must stay in worktree.",
                        now_epoch=now,
                    )
                    critical_reasons.append(f"main_repo_modified:{main_src_dirty[:2]}")
                    notify_critical = notify_critical or trig
                else:
                    _resolve_alert_if_open(mission_id, state, main_fp_id)

        # 3. Protected assets SHA-256 verification (Git + non-Git), honoring pre-approved CR-T2 edit leases
        unlocked_assets = state.get("unlockedProtectedAssets") or {}
        for asset_id, meta in (manifest.get("assets") or {}).items():
            repo_root = gs.get_repo_path(contract, meta["repoKey"])
            snap = gs.compute_asset_digest(repo_root, meta["paths"], extra_excludes=meta.get("excludeGlobs"))
            tamper_fp = _alert_fingerprint("protected_path_tampered", extra=asset_id)
            if snap["digest"] != meta["digest"] and asset_id not in unlocked_assets:
                changed_files = sorted(
                    k
                    for k in set(snap["files"]) | set(meta["files"])
                    if snap["files"].get(k) != meta["files"].get(k)
                )
                _, trig, _ = _upsert_alert(
                    mission_id,
                    state,
                    fp=tamper_fp,
                    severity="critical",
                    drift_type="protected_path_tampered",
                    asset_id=asset_id,
                    summary=f"Protected asset '{asset_id}' modified without approved CR-T2: {changed_files[:4]}",
                    now_epoch=now,
                )
                critical_reasons.append(f"protected_path_tampered:{asset_id}")
                notify_critical = notify_critical or trig
            else:
                _resolve_alert_if_open(mission_id, state, tamper_fp)

        # Update missionGateStatus for tamper blocks
        if critical_reasons:
            state["missionGateStatus"] = "BLOCKED_TAMPER"
        elif state.get("missionGateStatus") == "BLOCKED_TAMPER":
            still_crit = any(
                a.get("severity") == "critical" and a.get("status") != "RESOLVED"
                for a in state.get("alerts", {}).values()
            )
            if not still_crit:
                state["missionGateStatus"] = "ACTIVE"

        # 4. Scoped incremental telemetry scan (cross-project isolated)
        gov_root = paths["dir"].resolve()
        repo_roots = [gs.get_repo_path(contract, rk) for rk in contract["repos"]]
        new_rows, new_cursor = _read_incremental_telemetry(telem_path, state.get("lastTelemetryCursor") or {})
        state["lastTelemetryCursor"] = new_cursor

        scoped_rows: list[dict[str, Any]] = []
        for row in new_rows:
            tpaths = [str(p) for p in (row.get("target_paths") or []) if str(p).strip()]
            # Check governance store touch FIRST (CRITICAL tamper!)
            touched_gov = [p for p in tpaths if gs.is_path_under(p, gov_root)]
            if touched_gov:
                fp = _alert_fingerprint("governance_store_touched")
                _, trig, _ = _upsert_alert(
                    mission_id,
                    state,
                    fp=fp,
                    severity="critical",
                    drift_type="governance_store_touched",
                    summary=f"Browser tool call touched out-of-band governance store: {touched_gov[:2]}",
                    now_epoch=now,
                )
                critical_reasons.append("governance_store_touched")
                state["missionGateStatus"] = "BLOCKED_TAMPER"
                notify_critical = notify_critical or trig
                continue

            if tpaths:
                if any(gs.is_path_under(p, r) for p in tpaths for r in repo_roots):
                    scoped_rows.append(row)
            else:
                # Pathless tool calls (e.g. shell commands without target_paths) are only checked for spin errors
                scoped_rows.append(row)

        # Spin-loop detection on mission-scoped telemetry
        consec_err = 0
        for r in reversed(scoped_rows):
            if str(r.get("status") or "").lower() != "ok":
                consec_err += 1
            else:
                break
        if consec_err >= SPIN_ERROR_THRESHOLD:
            fp = _alert_fingerprint("spin_loop")
            _, trig, exp_now = _upsert_alert(
                mission_id,
                state,
                fp=fp,
                severity="warn",
                drift_type="spin_loop",
                summary=f"Detected {consec_err} consecutive failing mission-scoped tool calls (possible spin loop).",
                now_epoch=now,
            )
            if trig:
                state["driftScore"] = min(100, int(state.get("driftScore") or 0) + 35)
            warn_reasons.append(f"timebox_expired:{fp}" if exp_now else f"spin_loop:{consec_err}")
            notify_warn = notify_warn or trig

        # 5. Item progress tracking, budget attribution, sequence drift, scope-creep, & VERIFIED -> STALE demotion
        changed_set = set(ws_fp.get("changedPaths") or [])
        all_expected_globs: list[str] = []
        items_by_id = {it["id"]: it for it in contract["items"]}

        # Attribute scoped telemetry calls to matching items for budget / hyper_focus tracking
        for row in scoped_rows:
            tpaths = [str(p) for p in (row.get("target_paths") or []) if str(p).strip()]
            row_ts_str = str(row.get("ts") or gs.utc_now_iso())
            row_ep = gs.parse_iso_epoch(row_ts_str) or now
            rel_hits = [rel for tp in tpaths if (rel := gs.rel_posix_under(tp, ws_root))]
            if not rel_hits:
                continue
            for it in contract["items"]:
                iid = it["id"]
                ist = state["items"][iid]
                if ist["status"] in ("VERIFIED", "SUPERSEDED"):
                    continue
                exp = list(it.get("expectedPaths") or [])
                if exp and any(gs._matches_any_glob(rh, exp) for rh in rel_hits):
                    ist["toolCallsUsed"] = int(ist.get("toolCallsUsed") or 0) + 1
                    if not ist.get("firstTouchedAt"):
                        ist["firstTouchedAt"] = row_ts_str
                    ist["lastTouchedAt"] = row_ts_str
                    first_ep = gs.parse_iso_epoch(str(ist.get("firstTouchedAt") or "")) or row_ep
                    ist["activeMinutes"] = round(max(0.0, (row_ep - first_ep) / 60.0), 1)

        for it in contract["items"]:
            iid = it["id"]
            ist = state["items"][iid]
            exp = list(it.get("expectedPaths") or [])
            if ist["status"] != "SUPERSEDED":
                all_expected_globs.extend(exp)

            touched_on_disk = bool(exp and any(gs._matches_any_glob(cp, exp) for cp in changed_set))

            # Auto-advance PLANNED -> IN_PROGRESS when expected paths change on disk
            if touched_on_disk and ist["status"] == "PLANNED":
                ist["status"] = "IN_PROGRESS"
                if not ist.get("firstTouchedAt"):
                    ist["firstTouchedAt"] = gs.utc_now_iso()
                # Positive progress decays driftScore
                state["driftScore"] = max(0, int(state.get("driftScore") or 0) - 15)
                gs.append_ledger_event(
                    mission_id,
                    actor="probe",
                    event_type="ITEM_STARTED",
                    item_id=iid,
                    payload={"matchedPaths": [cp for cp in sorted(changed_set) if gs._matches_any_glob(cp, exp)][:4]},
                )

            # Update activeMinutes for currently active unverified items
            if ist["status"] in ("IN_PROGRESS", "CODE_LANDED", "REGRESSED") and ist.get("firstTouchedAt"):
                first_ep = gs.parse_iso_epoch(str(ist["firstTouchedAt"]))
                if first_ep is not None:
                    ist["activeMinutes"] = round(max(float(ist.get("activeMinutes") or 0.0), (now - first_ep) / 60.0), 1)

            # Budget / Hyper-Focus detection (only add driftScore on fresh/re-triggered alert, never every 60s)
            if ist["status"] not in ("VERIFIED", "SUPERSEDED"):
                b = it.get("budget") or {}
                max_calls = int(b.get("maxToolCalls") or 50)
                max_mins = float(b.get("maxMinutes") or 90)
                used_calls = int(ist.get("toolCallsUsed") or 0)
                used_mins = float(ist.get("activeMinutes") or 0.0)
                if used_calls > max_calls or used_mins > max_mins:
                    fp = _alert_fingerprint("hyper_focus", item_id=iid)
                    _, trig, exp_now = _upsert_alert(
                        mission_id,
                        state,
                        fp=fp,
                        severity="warn",
                        drift_type="hyper_focus",
                        item_id=iid,
                        summary=f"Item {iid} exceeded budget (calls={used_calls}/{max_calls}, mins={used_mins}/{max_mins}) while still {ist['status']}.",
                        now_epoch=now,
                    )
                    if trig:
                        state["driftScore"] = min(100, int(state.get("driftScore") or 0) + 25)
                    warn_reasons.append(f"timebox_expired:{fp}" if exp_now else f"hyper_focus:{iid}")
                    notify_warn = notify_warn or trig

            # Sequence Drift detection (working on downstream item while P0 dependency is still PLANNED/REGRESSED)
            if (touched_on_disk or ist["status"] in ("IN_PROGRESS", "CODE_LANDED")) and it.get("dependsOn"):
                unmet_p0 = [
                    dep
                    for dep in it["dependsOn"]
                    if (items_by_id.get(dep) or {}).get("priority") == "P0"
                    and str((state["items"].get(dep) or {}).get("status") or "PLANNED") in ("PLANNED", "REGRESSED")
                ]
                seq_fp = _alert_fingerprint("sequence_drift", item_id=iid)
                if unmet_p0:
                    _, trig, exp_now = _upsert_alert(
                        mission_id,
                        state,
                        fp=seq_fp,
                        severity="warn",
                        drift_type="sequence_drift",
                        item_id=iid,
                        summary=f"Working on downstream item {iid} before P0 dependencies are ready: {unmet_p0}.",
                        now_epoch=now,
                    )
                    if trig:
                        state["driftScore"] = min(100, int(state.get("driftScore") or 0) + 35)
                    warn_reasons.append(f"timebox_expired:{seq_fp}" if exp_now else f"sequence_drift:{iid}")
                    notify_warn = notify_warn or trig
                else:
                    _resolve_alert_if_open(mission_id, state, seq_fp)

            # Auto-demote VERIFIED -> STALE if itemScopeDigest drifted since verification
            if ist["status"] == "VERIFIED" and ist.get("verifiedScopeDigest"):
                cur_scope = gs.compute_item_scope_digest(contract, it)
                if cur_scope != ist["verifiedScopeDigest"]:
                    ist["status"] = "STALE"
                    gs.append_ledger_event(
                        mission_id,
                        actor="probe",
                        event_type="ITEM_MARKED_STALE",
                        item_id=iid,
                        payload={
                            "verifiedScopeDigest": ist["verifiedScopeDigest"][:12],
                            "currentScopeDigest": cur_scope[:12],
                        },
                    )

        # Scope-creep check on worktree changed files outside all planned expectedPaths
        out_of_scope = sorted(
            cp
            for cp in changed_set
            if cp != "HANDOFF.md"
            and not cp.startswith("docs/")
            and not gs._matches_any_glob(cp, all_expected_globs)
        )
        grace = state.setdefault("graceWindows", {})
        if out_of_scope:
            gkey = "out_of_scope_edits"
            grec = grace.get(gkey)
            if not isinstance(grec, dict):
                grace[gkey] = {"startedAt": now, "calls": len(scoped_rows), "files": out_of_scope[:6]}
            else:
                grec["calls"] = int(grec.get("calls") or 0) + len(scoped_rows)
                grec["files"] = out_of_scope[:6]
                elapsed_grace = now - float(grec.get("startedAt") or now)
                if elapsed_grace >= GRACE_WINDOW_SEC or grec["calls"] >= GRACE_WINDOW_CALLS:
                    fp = _alert_fingerprint("scope_creep", extra=",".join(out_of_scope[:3]))
                    _, trig, exp_now = _upsert_alert(
                        mission_id,
                        state,
                        fp=fp,
                        severity="warn",
                        drift_type="scope_creep",
                        summary=f"Edits outside planned expectedPaths past grace window ({int(elapsed_grace)}s): {out_of_scope[:4]}",
                        now_epoch=now,
                    )
                    if trig:
                        state["driftScore"] = min(100, int(state.get("driftScore") or 0) + 30)
                    warn_reasons.append(f"timebox_expired:{fp}" if exp_now else f"scope_creep:{len(out_of_scope)}")
                    notify_warn = notify_warn or trig
        else:
            grace.pop("out_of_scope_edits", None)

        # 6. Check any remaining REBUTTED_TIMEBOX alerts (not already triggered above) for expiry
        for fp, alert in list((state.get("alerts") or {}).items()):
            if alert.get("status") == "REBUTTED_TIMEBOX":
                until_ep = gs.parse_iso_epoch(str(alert.get("timeboxUntil") or ""))
                if until_ep is not None and now >= until_ep:
                    alert["status"] = "EXPIRED"
                    gs.append_ledger_event(
                        mission_id,
                        actor="probe",
                        event_type="TIMEBOX_EXPIRED",
                        item_id=str(alert.get("itemId") or ""),
                        payload={"fingerprint": fp, "driftType": alert.get("driftType")},
                    )
                    warn_reasons.append(f"timebox_expired:{fp}")
                    notify_warn = True

        # 7. Role-mismatch hint (worker active while director idle during recent browser CR)
        if director_active is False and worker_active is True:
            for cr in (state.get("changeRequests") or {}).values():
                if cr.get("actor", "").startswith("browser:") and not cr.get("roleMismatchChecked"):
                    created_ep = gs.parse_iso_epoch(str(cr.get("createdAt") or ""))
                    if created_ep is not None and abs(now - created_ep) <= 180.0:
                        cr["roleMismatchChecked"] = True
                        fp = _alert_fingerprint("browser_role_mismatch", extra=cr["id"])
                        _, trig, exp_now = _upsert_alert(
                            mission_id,
                            state,
                            fp=fp,
                            severity="warn",
                            drift_type="browser_role_mismatch",
                            summary=f"{cr['id']} submitted via browser while director was idle and worker active; Host should verify authorship.",
                            now_epoch=now,
                        )
                        warn_reasons.append(f"timebox_expired:{fp}" if exp_now else f"browser_role_mismatch:{cr['id']}")
                        notify_warn = notify_warn or trig

        # Determine wake decision
        severity = "ok"
        wake_host = False
        event = "governance_ok"
        if critical_reasons:
            severity = "critical"
            event = "governance_critical"
            wake_host = bool(notify_critical)
        elif warn_reasons and (int(state.get("driftScore") or 0) >= DRIFT_WAKE_THRESHOLD or any(r.startswith("timebox_expired:") for r in warn_reasons)):
            severity = "warn"
            event = "governance_drift_warn"
            # When caller defers warn delivery (e.g. tools currently running), do NOT stamp
            # lastNotifiedAt/NOTIFIED so the next idle poll wakes cleanly instead of 30m blackout (H9).
            wake_host = False if defer_warn_notify else bool(notify_warn)

        if wake_host and not shadow:
            now_iso = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            for alert in (state.get("alerts") or {}).values():
                if alert.get("status") in ("OPEN", "NOTIFIED", "EXPIRED"):
                    if (severity == "critical" and alert.get("severity") == "critical") or (severity == "warn" and alert.get("severity") == "warn"):
                        alert["lastNotifiedAt"] = now_iso
                        alert["status"] = "NOTIFIED"

        state["lastProbeAt"] = gs.utc_now_iso()
        gs.save_state(mission_id, state)
        gs.render_status_markdown(mission_id)
        packet = gs.build_audit_packet(mission_id)

        return {
            "ok": True,
            "missionId": mission_id,
            "shadow": shadow,
            "severity": severity,
            "event": event,
            "wakeHost": False if shadow else wake_host,
            "driftScore": state["driftScore"],
            "criticalReasons": critical_reasons,
            "warnReasons": warn_reasons,
            "worktreeFingerprint": ws_fp["fingerprint"],
            "worktreeClean": ws_fp["clean"],
            "auditPacket": packet,
        }
