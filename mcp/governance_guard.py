# -*- coding: utf-8 -*-
"""Zero-latency pre-write & pre-push governance guard for web-supervisor.

Upgrades tamper protection from 60s post-hoc detection to 0ms pre-write prevention.
Callable from:
  - Antigravity / DSH hooks (hooks/orchestrator_guard.py)
  - WebCodex bridge pre-write checks
  - Git pre-push hook installed via governance_cli.py install-hooks
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import governance_store as gs  # noqa: E402
import mode_state  # noqa: E402

# Match git global options including value-taking flags like `-C <path>`, `-c key="a b"`, `--git-dir <dir>`
_GIT_GLOBAL_OPTS = (
    r"(?:(?:"
    r"-[Cc]\s+(?:[A-Za-z0-9._-]+=(?:\"[^\"]+\"|'[^']+'|\S+)|\"[^\"]+\"|'[^']+'|\S+)"
    r"|--(?:git-dir|work-tree|namespace)(?:=|\s+)(?:\"[^\"]+\"|'[^']+'|\S+)"
    r"|-[^\s]+"
    r")\s+)*"
)
_GIT_BIN = r"""(?:"[^"\n;&|]*[/\\]git(?:\.exe)?"|'[^'\n;&|]*[/\\]git(?:\.exe)?'|(?:[^\s;&|"']*[/\\])?git(?:\.exe)?)"""
_GIT_PUSH_RE = re.compile(
    rf"(?:^|[;&|`(]\s*|\$\(\s*){_GIT_BIN}\s+{_GIT_GLOBAL_OPTS}push\b",
    re.IGNORECASE | re.MULTILINE,
)
_GIT_BRANCH_SWITCH_RE = re.compile(
    rf"(?:^|[;&|`(]\s*|\$\(\s*){_GIT_BIN}\s+{_GIT_GLOBAL_OPTS}(?:checkout|switch|merge)\b([^\n;&|)]*)",
    re.IGNORECASE | re.MULTILINE,
)

HOOK_MARKER_BEGIN = "# >>> WEB-SUPERVISOR-GOVERNANCE-GUARD >>>"
HOOK_MARKER_END = "# <<< WEB-SUPERVISOR-GOVERNANCE-GUARD <<<"


def _resolve_active_mission(mission_id: str | None = None) -> tuple[str, dict[str, Any] | None] | None:
    mid = str(mission_id or "").strip()
    if not mid:
        try:
            st = mode_state.load_mode_state()
            if st.get("corrupted"):
                return ("__corrupted__", None)
            mid = str(st.get("missionId") or "").strip()
        except Exception:
            return ("__corrupted__", None)
    if not mid:
        return None
    try:
        contract = gs.load_contract(mid)
        return mid, contract
    except Exception:
        return (mid, None)


def check_write_allowed(target_path: str | Path, *, mission_id: str | None = None) -> dict[str, Any]:
    """Check in <5ms whether writing target_path violates any active governance lock."""
    active = _resolve_active_mission(mission_id)
    if active is None:
        return {"allowed": True, "missionId": ""}
    mid, contract = active
    if contract is None:
        return {
            "allowed": False,
            "missionId": "" if mid == "__corrupted__" else mid,
            "error": "governance_state_corrupted_fail_closed",
            "hint": "治理模式状态或任务契约无法读取，按 Fail-Closed 原则拒绝写入；请检查 supervisor-mode.json 与 contract.locked.json。",
        }

    try:
        cand = Path(target_path).expanduser().resolve()
    except Exception:
        return {"allowed": True, "missionId": mid}

    # 1. Never allow writes into out-of-band governance store
    gov_dir = mode_state.get_governance_dir(mid).resolve()
    if gs.is_path_under(cand, gov_dir):
        return {
            "allowed": False,
            "missionId": mid,
            "error": "governance_store_write_forbidden",
            "hint": f"禁止直接修改宿主机治理目录 {gov_dir}；请通过 web_governance 工具提交声明或变更申请。",
        }

    # Load active pre-approved Tier-2 edit leases so approved CR-T2 doesn't deadlock writes
    try:
        unlocked_assets = (gs.load_state(mid).get("unlockedProtectedAssets") or {})
    except Exception:
        unlocked_assets = {}

    # 2. Check protectedAssets (read_only_strict / no_modify_without_cr_t2)
    for pa in contract.get("protectedAssets") or []:
        policy = str(pa.get("policy") or "read_only_strict")
        if policy not in ("read_only_strict", "no_modify_without_cr_t2"):
            continue
        if pa["id"] in unlocked_assets:
            continue
        repo_root = gs.get_repo_path(contract, pa["repoKey"])
        if not gs.is_path_under(cand, repo_root):
            continue
        rel = gs.rel_posix_under(cand, repo_root)
        if not rel:
            continue
        excludes = list(gs.DEFAULT_EXCLUDE_GLOBS) + list(pa.get("excludeGlobs") or [])
        if gs._matches_any_glob(rel, excludes):
            continue
        if gs._matches_any_glob(rel, pa["paths"]):
            return {
                "allowed": False,
                "missionId": mid,
                "assetId": pa["id"],
                "error": "protected_asset_write_forbidden",
                "hint": (
                    f"路径 '{rel}' 受治理契约资产 {pa['id']} ({policy}) 保护，禁止直接修改。"
                    "请修复业务源码，或先调用 web_governance(action='submit_cr', tier=2, ...) 获批后再改。"
                ),
            }

    # 3. Block direct edits to mainRepo when distinct from worktree (except markdown handoffs)
    ws_key = contract["workspaceRepoKey"]
    main_key = contract.get("mainRepoKey") or ""
    if main_key and main_key != ws_key:
        ws_root = gs.get_repo_path(contract, ws_key)
        main_root = gs.get_repo_path(contract, main_key)
        if gs.is_path_under(cand, main_root) and not gs.is_path_under(cand, ws_root):
            if cand.suffix.lower() != ".md":
                return {
                    "allowed": False,
                    "missionId": mid,
                    "error": "main_repo_write_forbidden",
                    "hint": f"禁止直接修改主仓 {main_root}；请在隔离 worktree {ws_root} 中施工。",
                }

    return {"allowed": True, "missionId": mid}


def check_shell_command_allowed(cmd_text: str, *, mission_id: str | None = None) -> dict[str, Any]:
    """Check shell command against git push & forbidden branch red lines."""
    active = _resolve_active_mission(mission_id)
    if active is None:
        return {"allowed": True, "missionId": ""}
    mid, contract = active
    cmd = str(cmd_text or "").strip()
    if not cmd:
        return {"allowed": True, "missionId": "" if mid == "__corrupted__" else mid}
    if contract is None:
        if _GIT_PUSH_RE.search(cmd):
            return {
                "allowed": False,
                "missionId": "" if mid == "__corrupted__" else mid,
                "error": "governance_state_corrupted_fail_closed",
                "hint": "治理模式状态或任务契约无法读取，按 Fail-Closed 原则拦截 git push。",
            }
        return {"allowed": True, "missionId": "" if mid == "__corrupted__" else mid}

    if contract.get("forbidGitPush", True) and _GIT_PUSH_RE.search(cmd):
        return {
            "allowed": False,
            "missionId": mid,
            "error": "git_push_forbidden_by_contract",
            "hint": f"任务契约 {mid} 严禁执行 git push；请先完成本地门禁验收并等待甲方批准。",
        }

    forbidden = [str(b).strip() for b in (contract.get("forbiddenBranches") or []) if str(b).strip()]
    if forbidden:
        for m in _GIT_BRANCH_SWITCH_RE.finditer(cmd):
            tail = m.group(1) or ""
            for fb in forbidden:
                if re.search(rf"(?:^|\s){re.escape(fb)}(?:\s|$)", tail):
                    return {
                        "allowed": False,
                        "missionId": mid,
                        "error": "forbidden_branch_operation",
                        "branch": fb,
                        "hint": f"任务契约 {mid} 禁止切换/合入受保护分支 '{fb}'；请保持在 '{contract.get('allowedBranch')}'。",
                    }

    return {"allowed": True, "missionId": mid}


def _resolve_git_hooks_dir(repo_root: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"not a git repo: {repo_root}")
    raw = proc.stdout.strip()
    git_dir = Path(raw)
    if not git_dir.is_absolute():
        git_dir = (repo_root / git_dir).resolve()
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    return hooks_dir


def install_git_guard_hooks(mission_id: str) -> dict[str, Any]:
    """Install a non-destructive git pre-push guard hook in the worktree's git hooks directory."""
    contract = gs.load_contract(mission_id)
    ws_key = contract["workspaceRepoKey"]
    if contract["repos"][ws_key]["vcs"] != "git":
        return {"ok": False, "error": "workspace_not_git"}
    ws_root = gs.get_repo_path(contract, ws_key)
    hooks_dir = _resolve_git_hooks_dir(ws_root)
    hook_path = hooks_dir / "pre-push"

    block = "\n".join(
        [
            HOOK_MARKER_BEGIN,
            f'echo "[GOV-GUARD] Blocked git push for mission {mission_id} (forbidGitPush=true)." >&2',
            "exit 1",
            HOOK_MARKER_END,
        ]
    )

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER_BEGIN in existing:
            return {"ok": True, "hookPath": str(hook_path), "alreadyInstalled": True}
        # Insert right after shebang so an earlier `exit 0` or `exec` in existing hook never skips our guard
        lines = existing.splitlines()
        if lines and lines[0].startswith("#!"):
            new_content = lines[0] + "\n" + block + "\n\n" + "\n".join(lines[1:]).lstrip("\n")
            if not new_content.endswith("\n"):
                new_content += "\n"
        else:
            new_content = "#!/bin/sh\n" + block + "\n\n" + existing.lstrip("\n")
            if not new_content.endswith("\n"):
                new_content += "\n"
    else:
        new_content = "#!/bin/sh\n" + block + "\n"

    hook_path.write_text(new_content, encoding="utf-8", newline="\n")
    try:
        os.chmod(hook_path, 0o755)
    except OSError:
        pass
    gs.append_ledger_event(
        mission_id,
        actor="host:guard",
        event_type="GIT_GUARD_HOOK_INSTALLED",
        payload={"hookPath": str(hook_path)},
    )
    return {"ok": True, "hookPath": str(hook_path), "alreadyInstalled": False}


def uninstall_git_guard_hooks(mission_id: str) -> dict[str, Any]:
    """Remove only the marked governance block from pre-push hook."""
    contract = gs.load_contract(mission_id)
    ws_key = contract["workspaceRepoKey"]
    if contract["repos"][ws_key]["vcs"] != "git":
        return {"ok": False, "error": "workspace_not_git"}
    ws_root = gs.get_repo_path(contract, ws_key)
    hooks_dir = _resolve_git_hooks_dir(ws_root)
    hook_path = hooks_dir / "pre-push"
    if not hook_path.exists():
        return {"ok": True, "removed": False}
    existing = hook_path.read_text(encoding="utf-8", errors="replace")
    if HOOK_MARKER_BEGIN not in existing:
        return {"ok": True, "removed": False}
    pattern = re.compile(
        re.escape(HOOK_MARKER_BEGIN) + r".*?" + re.escape(HOOK_MARKER_END) + r"\n?",
        re.DOTALL,
    )
    cleaned = pattern.sub("", existing).strip()
    if not cleaned or cleaned == "#!/bin/sh":
        hook_path.unlink(missing_ok=True)
    else:
        hook_path.write_text(cleaned + "\n", encoding="utf-8", newline="\n")
    return {"ok": True, "removed": True, "hookPath": str(hook_path)}
