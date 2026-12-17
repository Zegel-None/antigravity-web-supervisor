# -*- coding: utf-8 -*-
"""Out-of-band deterministic governance store for web-supervisor plan auditing.

Zero third-party dependencies. Persists authoritative mission state outside the
business repository under ~/mcp-superassistant/governance/<missionId>/:
  - contract.locked.json      Canonical locked mission contract (pure JSON)
  - protected_manifest.json   SHA-256 baseline hashes (Git and non-Git assets)
  - ledger.jsonl              Append-only SHA-256 hash-chained audit & evidence log
  - state.json                Atomic materialized state snapshot
  - STATUS.md                 Engine-rendered read-only status projection
  - evidence/ev_XXXX.json     Independent verifier receipts
"""

from __future__ import annotations

import datetime
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import mode_state

SCHEMA_VERSION = 1

ITEM_STATUSES = (
    "PLANNED",
    "IN_PROGRESS",
    "CODE_LANDED",
    "SELF_REPORTED_DONE",
    "VERIFIED",
    "STALE",
    "REGRESSED",
    "SUPERSEDED",
)

MISSION_GATE_STATUSES = (
    "ACTIVE",
    "BLOCKED_TAMPER",
    "GATE_FAILED",
    "GATE_PASSED",
)

ALERT_STATUSES = (
    "OPEN",
    "NOTIFIED",
    "REBUTTED_TIMEBOX",
    "RESOLVED",
    "EXPIRED",
)

CHECK_TYPES = ("cmd", "http", "metric_json")
CHECK_MODES = ("exec_fresh", "wrapped_runner")
GATE_IMPACTS = ("none", "strengthened", "relaxed")

DEFAULT_EXCLUDE_GLOBS = (
    "**/__pycache__/**",
    "__pycache__/**",
    "**/*.pyc",
    "*.pyc",
    "**/.pytest_cache/**",
    ".pytest_cache/**",
    "**/.ruff_cache/**",
    ".ruff_cache/**",
    "**/.git/**",
    ".git/**",
)

_TEMPLATE_RE = re.compile(r"\$\{repos\.([A-Za-z0-9_-]+)\.path\}")


def utc_now_iso() -> str:
    return mode_state._utc_now_iso()


def parse_iso_epoch(ts: str) -> float | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _to_posix_rel(rel: str | Path) -> str:
    s = str(rel).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def is_path_under(candidate: str | Path, root: str | Path) -> bool:
    """Canonical cross-platform (Windows/POSIX) path containment check."""
    try:
        cand_r = Path(candidate).expanduser().resolve()
        root_r = Path(root).expanduser().resolve()
    except Exception:
        c = os.path.normcase(str(candidate))
        r = os.path.normcase(str(root))
        sep = os.sep
        prefix = r if r.endswith(sep) else r + sep
        return c == r or c.startswith(prefix)
    try:
        cand_r.relative_to(root_r)
        return True
    except ValueError:
        c = os.path.normcase(str(cand_r))
        r = os.path.normcase(str(root_r))
        sep = os.sep
        prefix = r if r.endswith(sep) else r + sep
        return c == r or c.startswith(prefix)


def rel_posix_under(candidate: str | Path, root: str | Path) -> str:
    """Return POSIX relative path if candidate is strictly under root, else ''."""
    try:
        cand_r = Path(candidate).expanduser().resolve()
        root_r = Path(root).expanduser().resolve()
        return cand_r.relative_to(root_r).as_posix()
    except Exception:
        c = os.path.normcase(str(Path(candidate).expanduser()))
        r = os.path.normcase(str(Path(root).expanduser()))
        sep = os.sep
        if c.startswith(r + sep):
            return str(Path(candidate).expanduser())[len(str(Path(root).expanduser())) + 1 :].replace("\\", "/")
        return ""


def _matches_any_glob(rel_posix: str, globs: tuple[str, ...] | list[str]) -> bool:
    rel = _to_posix_rel(rel_posix)
    rel_cmp = rel.lower() if os.name == "nt" else rel
    parts = rel_cmp.split("/")
    for pattern in globs:
        pat = _to_posix_rel(pattern)
        if not pat:
            continue
        pat_cmp = pat.lower() if os.name == "nt" else pat
        has_magic = any(ch in pat for ch in ("*", "?", "["))
        if not has_magic:
            # Parity with expand_asset_files: bare directory paths protect every file beneath them
            if rel_cmp == pat_cmp or rel_cmp.startswith(pat_cmp + "/"):
                return True
            continue
        if fnmatch.fnmatch(rel, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:]):
            return True
        # Parity with Path.glob: `/**/` also matches zero intermediate directories
        if "/**/" in pat:
            collapsed = pat
            while "/**/" in collapsed:
                collapsed = collapsed.replace("/**/", "/", 1)
                if fnmatch.fnmatch(rel, collapsed):
                    return True
                if collapsed.startswith("**/") and fnmatch.fnmatch(rel, collapsed[3:]):
                    return True
        if pat.endswith("/**"):
            prefix = pat_cmp[:-3].rstrip("/")
            if prefix.startswith("**/"):
                sub = prefix[3:]
                if sub in parts:
                    return True
            elif rel_cmp == prefix or rel_cmp.startswith(prefix + "/"):
                return True
    return False


def expand_asset_files(
    repo_root: Path,
    patterns: list[str],
    extra_excludes: list[str] | None = None,
) -> list[str]:
    """Expand relative file/glob patterns deterministically, excluding cache/bytecode artifacts."""
    root = repo_root.resolve()
    excludes = list(DEFAULT_EXCLUDE_GLOBS) + list(extra_excludes or [])
    matched: set[str] = set()

    for raw_pat in patterns:
        pat = _to_posix_rel(raw_pat)
        if not pat:
            continue
        has_magic = any(ch in pat for ch in ("*", "?", "["))
        if not has_magic:
            candidate = (root / pat)
            if candidate.is_file():
                rel = _to_posix_rel(candidate.relative_to(root))
                if not _matches_any_glob(rel, excludes):
                    matched.add(rel)
            elif candidate.is_dir():
                for sub in candidate.rglob("*"):
                    if sub.is_file():
                        rel = _to_posix_rel(sub.relative_to(root))
                        if not _matches_any_glob(rel, excludes):
                            matched.add(rel)
            continue

        # Handle glob patterns cleanly (including trailing '/**' directories)
        if pat.endswith("/**"):
            base_dir = root / pat[:-3].rstrip("/")
            if base_dir.is_dir():
                for sub in base_dir.rglob("*"):
                    if sub.is_file():
                        rel = _to_posix_rel(sub.relative_to(root))
                        if not _matches_any_glob(rel, excludes):
                            matched.add(rel)
            continue

        for sub in root.glob(pat):
            if sub.is_file():
                rel = _to_posix_rel(sub.relative_to(root))
                if not _matches_any_glob(rel, excludes):
                    matched.add(rel)

    return sorted(matched)


def compute_asset_digest(
    repo_root: Path,
    patterns: list[str],
    extra_excludes: list[str] | None = None,
) -> dict[str, Any]:
    """Compute deterministic SHA-256 digest over matched files (sorted relative path + file SHA-256)."""
    root = repo_root.resolve()
    files = expand_asset_files(root, patterns, extra_excludes=extra_excludes)
    file_hashes: dict[str, str] = {}
    for rel in files:
        file_hashes[rel] = sha256_file(root / rel)
    digest = sha256_bytes(canonical_json_bytes(file_hashes))
    return {
        "digest": digest,
        "fileCount": len(file_hashes),
        "files": file_hashes,
    }


def _run_git(repo_root: Path, args: list[str], timeout_sec: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", str(repo_root), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def _parse_porcelain_entries(porcelain_out: str) -> list[tuple[str, str]]:
    """Parse `git status --porcelain=v1` output into (xy_code, rel_posix_path) pairs."""
    entries: list[tuple[str, str]] = []
    for line in porcelain_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        raw_p = line[3:].strip().strip('"')
        if " -> " in raw_p:
            raw_p = raw_p.split(" -> ", 1)[1].strip().strip('"')
        rel = _to_posix_rel(raw_p)
        if rel:
            entries.append((code, rel))
    return entries


def check_git_clean_for_paths(repo_root: Path, rel_paths: list[str]) -> list[str]:
    """Return list of dirty/untracked relative paths among rel_paths inside a Git repo.

    Queries `git status --porcelain=v1 -uall` once and intersects in Python to avoid
    Windows CreateProcess 32K command-line length limits (WinError 206) on large globs.
    """
    if not rel_paths:
        return []
    wanted = {_to_posix_rel(p) for p in rel_paths}
    rc, out, _ = _run_git(repo_root, ["status", "--porcelain=v1", "-uall"])
    if rc != 0:
        return []
    dirty = [rel for _, rel in _parse_porcelain_entries(out) if rel in wanted]
    return sorted(set(dirty))


def compute_worktree_fingerprint(repo_root: Path, vcs: str = "git") -> dict[str, Any]:
    """Compute full working-tree fingerprint binding HEAD + tracked diff + untracked files.

    Solves the Dirty Worktree Paradox: two different uncommitted trees on the same HEAD
    produce distinct fingerprints.
    """
    root = repo_root.resolve()
    if vcs != "git" or not (root / ".git").exists():
        # Non-git directory fallback: hash all non-excluded files
        snap = compute_asset_digest(root, ["**/*"])
        return {
            "vcs": "none",
            "branch": "",
            "head": "",
            "clean": True,
            "trackedDiffHash": "",
            "untrackedHash": snap["digest"],
            "changedPaths": [],
            "fingerprint": snap["digest"],
        }

    rc_h, out_h, _ = _run_git(root, ["rev-parse", "HEAD"])
    head = out_h.strip() if rc_h == 0 else ""
    rc_b, out_b, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = out_b.strip() if rc_b == 0 else ""

    rc_s, out_s, _ = _run_git(root, ["status", "--porcelain=v1", "-uall"])
    changed_paths: list[str] = []
    untracked_hashes: dict[str, str] = {}
    if rc_s == 0:
        for code, rel in _parse_porcelain_entries(out_s):
            if _matches_any_glob(rel, DEFAULT_EXCLUDE_GLOBS):
                continue
            changed_paths.append(rel)
            if code == "??":
                fpath = root / rel
                if fpath.is_file():
                    try:
                        untracked_hashes[rel] = sha256_file(fpath)
                    except OSError:
                        untracked_hashes[rel] = "unreadable"

    rc_d, out_d, _ = _run_git(root, ["diff", "HEAD"])
    tracked_diff_hash = sha256_text(out_d if rc_d == 0 else "")
    untracked_hash = sha256_bytes(canonical_json_bytes(untracked_hashes))
    clean = len(changed_paths) == 0 and tracked_diff_hash == sha256_text("")
    fp_payload = {
        "head": head,
        "branch": branch,
        "trackedDiffHash": tracked_diff_hash,
        "untrackedHash": untracked_hash,
    }
    return {
        "vcs": "git",
        "branch": branch,
        "head": head,
        "clean": clean,
        "trackedDiffHash": tracked_diff_hash,
        "untrackedHash": untracked_hash,
        "changedPaths": sorted(set(changed_paths)),
        "fingerprint": sha256_bytes(canonical_json_bytes(fp_payload)),
    }


def resolve_template(text: str, contract: dict[str, Any]) -> str:
    """Resolve only ${repos.<key>.path} placeholders."""
    repos = contract.get("repos") or {}

    def _repl(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in repos:
            raise ValueError(f"unknown repo key in template: {key!r}")
        return str(repos[key]["path"])

    return _TEMPLATE_RE.sub(_repl, str(text))


def get_repo_path(contract: dict[str, Any], repo_key: str) -> Path:
    repos = contract.get("repos") or {}
    if repo_key not in repos:
        raise ValueError(f"unknown repoKey: {repo_key!r}")
    return Path(str(repos[repo_key]["path"])).expanduser().resolve()


def _assert_safe_rel_path(raw: str, field_name: str) -> str:
    """Reject absolute paths or '..' traversal segments inside repo-relative contract patterns."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if Path(text).is_absolute() or re.match(r"^[A-Za-z]:", text) or text.startswith("/") or text.startswith("\\"):
        raise ValueError(f"absolute_path_forbidden_in_{field_name}:{text!r}")
    norm = _to_posix_rel(text)
    if ".." in norm.split("/"):
        raise ValueError(f"path_traversal_forbidden_in_{field_name}:{text!r}")
    return norm


def validate_contract(raw: Any) -> dict[str, Any]:
    """Validate and normalize a mission contract JSON object."""
    if not isinstance(raw, dict):
        raise ValueError("contract must be a JSON object")
    if int(raw.get("schemaVersion") or 0) != SCHEMA_VERSION:
        raise ValueError(f"unsupported schemaVersion: {raw.get('schemaVersion')!r} (expected {SCHEMA_VERSION})")

    mission_id = mode_state.sanitize_mission_id(str(raw.get("missionId") or ""))
    repos_raw = raw.get("repos")
    if not isinstance(repos_raw, dict) or not repos_raw:
        raise ValueError("contract.repos must be a non-empty object")

    repos: dict[str, dict[str, str]] = {}
    for k, v in repos_raw.items():
        if not isinstance(v, dict) or not str(v.get("path") or "").strip():
            raise ValueError(f"contract.repos[{k!r}] must specify 'path'")
        vcs = str(v.get("vcs") or "git").strip().lower()
        if vcs not in ("git", "none"):
            raise ValueError(f"contract.repos[{k!r}].vcs must be 'git' or 'none'")
        repos[str(k)] = {"path": str(v["path"]).strip(), "vcs": vcs}

    ws_key = str(raw.get("workspaceRepoKey") or "").strip()
    if ws_key not in repos:
        raise ValueError(f"workspaceRepoKey {ws_key!r} not found in contract.repos")

    main_key = str(raw.get("mainRepoKey") or "").strip()
    if main_key and main_key not in repos:
        raise ValueError(f"mainRepoKey {main_key!r} not found in contract.repos")

    protected_assets: list[dict[str, Any]] = []
    seen_pa: set[str] = set()
    for pa in raw.get("protectedAssets") or []:
        if not isinstance(pa, dict):
            raise ValueError("each protectedAssets entry must be an object")
        pid = str(pa.get("id") or "").strip()
        if not pid or pid in seen_pa:
            raise ValueError(f"invalid or duplicate protectedAsset id: {pid!r}")
        seen_pa.add(pid)
        rk = str(pa.get("repoKey") or "").strip()
        if rk not in repos:
            raise ValueError(f"protectedAsset {pid!r} references unknown repoKey {rk!r}")
        paths = [_assert_safe_rel_path(p, f"protectedAsset[{pid}].paths") for p in (pa.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ValueError(f"protectedAsset {pid!r} must specify non-empty paths")
        policy = str(pa.get("policy") or "read_only_strict").strip()
        protected_assets.append(
            {
                "id": pid,
                "repoKey": rk,
                "paths": paths,
                "policy": policy,
                "excludeGlobs": [
                    _assert_safe_rel_path(g, f"protectedAsset[{pid}].excludeGlobs")
                    for g in (pa.get("excludeGlobs") or [])
                    if str(g).strip()
                ],
            }
        )

    hard_red_lines: list[dict[str, Any]] = []
    seen_rl: set[str] = set()
    for rl in raw.get("hardRedLines") or []:
        if not isinstance(rl, dict):
            raise ValueError("each hardRedLines entry must be an object")
        rl_id = str(rl.get("id") or "").strip()
        if not rl_id or rl_id in seen_rl:
            raise ValueError(f"invalid or duplicate hardRedLine id: {rl_id!r}")
        seen_rl.add(rl_id)
        chk_type = str(rl.get("type") or "cmd").strip().lower()
        if chk_type not in CHECK_TYPES:
            raise ValueError(f"hardRedLine {rl_id!r} invalid type {chk_type!r}")
        chk_mode = str(rl.get("mode") or "exec_fresh").strip().lower()
        if chk_mode not in CHECK_MODES:
            raise ValueError(f"hardRedLine {rl_id!r} invalid mode {chk_mode!r}")
        entry = dict(rl)
        entry["id"] = rl_id
        entry["type"] = chk_type
        entry["mode"] = chk_mode
        entry["redactOutput"] = bool(rl.get("redactOutput", False))
        if chk_type in ("cmd", "metric_json"):
            rk = str(rl.get("repoKey") or ws_key).strip()
            if rk not in repos:
                raise ValueError(f"hardRedLine {rl_id!r} references unknown repoKey {rk!r}")
            entry["repoKey"] = rk
        if chk_type == "metric_json":
            if not str(rl.get("reportPath") or "").strip():
                raise ValueError(f"hardRedLine {rl_id!r} type=metric_json requires reportPath")
            entry["reportPath"] = str(rl["reportPath"]).strip()
            entry["baselinePath"] = str(rl.get("baselinePath") or "").strip()
            entry["assertions"] = list(rl.get("assertions") or [])
        hard_red_lines.append(entry)

    items_raw = raw.get("items")
    if not isinstance(items_raw, list) or not items_raw:
        raise ValueError("contract.items must be a non-empty list")

    items: list[dict[str, Any]] = []
    seen_items: set[str] = set()
    seen_checks: set[str] = set()
    for it in items_raw:
        if not isinstance(it, dict):
            raise ValueError("each item must be an object")
        iid = str(it.get("id") or "").strip()
        if not iid or iid in seen_items:
            raise ValueError(f"invalid or duplicate item id: {iid!r}")
        seen_items.add(iid)
        priority = str(it.get("priority") or "P1").strip().upper()
        if priority not in ("P0", "P1", "P2"):
            raise ValueError(f"item {iid!r} invalid priority {priority!r}")
        checks: list[dict[str, Any]] = []
        for chk in it.get("acceptanceChecks") or []:
            if not isinstance(chk, dict):
                raise ValueError(f"item {iid!r} acceptanceCheck must be an object")
            cid = str(chk.get("id") or "").strip()
            if not cid or cid in seen_checks:
                raise ValueError(f"invalid or duplicate check id: {cid!r}")
            seen_checks.add(cid)
            ctype = str(chk.get("type") or "cmd").strip().lower()
            if ctype not in CHECK_TYPES:
                raise ValueError(f"check {cid!r} invalid type {ctype!r}")
            cmode = str(chk.get("mode") or "exec_fresh").strip().lower()
            if cmode not in CHECK_MODES:
                raise ValueError(f"check {cid!r} invalid mode {cmode!r}")
            rk = str(chk.get("repoKey") or ws_key).strip()
            if ctype in ("cmd", "metric_json") and rk not in repos:
                raise ValueError(f"check {cid!r} references unknown repoKey {rk!r}")
            if ctype == "metric_json" and not str(chk.get("reportPath") or "").strip():
                raise ValueError(f"check {cid!r} type=metric_json requires reportPath")
            raw_cwd_rel = str(chk.get("cwdRel") or ".").strip()
            safe_cwd_rel = "." if raw_cwd_rel == "." else _assert_safe_rel_path(raw_cwd_rel, f"check[{cid}].cwdRel")
            norm_chk = {
                "id": cid,
                "type": ctype,
                "mode": cmode,
                "repoKey": rk,
                "cwdRel": safe_cwd_rel,
                "env": dict(chk.get("env") or {}),
                "cmd": list(chk.get("cmd") or []) if isinstance(chk.get("cmd"), list) else str(chk.get("cmd") or ""),
                "url": str(chk.get("url") or "").strip(),
                "jsonPath": str(chk.get("jsonPath") or "").strip(),
                "op": str(chk.get("op") or "eq").strip().lower(),
                "expected": chk.get("expected"),
                "expectRegex": str(chk.get("expectRegex") or ""),
                "reportPath": str(chk.get("reportPath") or "").strip(),
                "baselinePath": str(chk.get("baselinePath") or "").strip(),
                "assertions": list(chk.get("assertions") or []),
                "requireFresh": bool(chk.get("requireFresh", False)),
                "timeoutSec": int(chk.get("timeoutSec") or 120),
                "retrySolo": max(0, int(chk.get("retrySolo") or 0)),
                "redactOutput": bool(chk.get("redactOutput", False)),
            }
            checks.append(norm_chk)
        if priority == "P0" and not checks:
            raise ValueError(f"P0 item {iid!r} must define at least one executable acceptanceCheck")
        budget = it.get("budget") if isinstance(it.get("budget"), dict) else {}
        items.append(
            {
                "id": iid,
                "title": str(it.get("title") or iid).strip(),
                "priority": priority,
                "dependsOn": [str(d).strip() for d in (it.get("dependsOn") or []) if str(d).strip()],
                "expectedPaths": [
                    _assert_safe_rel_path(p, f"item[{iid}].expectedPaths")
                    for p in (it.get("expectedPaths") or [])
                    if str(p).strip()
                ],
                "budget": {
                    "maxToolCalls": max(5, int(budget.get("maxToolCalls") or 50)),
                    "maxMinutes": max(5, int(budget.get("maxMinutes") or 90)),
                },
                "acceptanceChecks": checks,
            }
        )

    for it in items:
        for dep in it["dependsOn"]:
            if dep not in seen_items:
                raise ValueError(f"item {it['id']!r} dependsOn unknown item {dep!r}")

    # Detect DAG dependency cycles
    deps_map = {it["id"]: list(it["dependsOn"]) for it in items}
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs_cycle(node: str) -> None:
        if node in visited:
            return
        if node in visiting:
            raise ValueError(f"dependency cycle detected involving item {node!r}")
        visiting.add(node)
        for nxt in deps_map.get(node) or []:
            _dfs_cycle(nxt)
        visiting.remove(node)
        visited.add(node)

    for node_id in deps_map:
        _dfs_cycle(node_id)

    return {
        "schemaVersion": SCHEMA_VERSION,
        "missionId": mission_id,
        "contractRevision": max(1, int(raw.get("contractRevision") or 1)),
        "title": str(raw.get("title") or mission_id).strip(),
        "workspaceRepoKey": ws_key,
        "mainRepoKey": main_key,
        "allowedBranch": str(raw.get("allowedBranch") or "").strip(),
        "forbiddenBranches": [str(b).strip() for b in (raw.get("forbiddenBranches") or []) if str(b).strip()],
        "forbidGitPush": bool(raw.get("forbidGitPush", True)),
        "requireCleanForGate": bool(raw.get("requireCleanForGate", True)),
        "repos": repos,
        "protectedAssets": protected_assets,
        "hardRedLines": hard_red_lines,
        "items": items,
    }


# ---------------------------------------------------------------------------
# Out-of-band governance directory helpers
# ---------------------------------------------------------------------------

def _paths(mission_id: str) -> dict[str, Path]:
    gdir = mode_state.get_governance_dir(mission_id)
    return {
        "dir": gdir,
        "contract": gdir / "contract.locked.json",
        "manifest": gdir / "protected_manifest.json",
        "ledger": gdir / "ledger.jsonl",
        "state": gdir / "state.json",
        "statusMd": gdir / "STATUS.md",
        "evidenceDir": gdir / "evidence",
        "logsDir": gdir / "evidence" / "logs",
        "verifierLock": gdir / ".verifier.lock",
    }


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_contract(mission_id: str) -> dict[str, Any]:
    p = _paths(mission_id)["contract"]
    if not p.exists():
        raise FileNotFoundError(f"mission not initialized: {mission_id!r} ({p})")
    return _read_json(p)


def load_manifest(mission_id: str) -> dict[str, Any]:
    p = _paths(mission_id)["manifest"]
    if not p.exists():
        raise FileNotFoundError(f"protected manifest missing: {p}")
    return _read_json(p)


def load_state(mission_id: str) -> dict[str, Any]:
    p = _paths(mission_id)["state"]
    if not p.exists():
        raise FileNotFoundError(f"governance state missing: {p}")
    return _read_json(p)


def save_state(mission_id: str, state: dict[str, Any]) -> dict[str, Any]:
    p = _paths(mission_id)["state"]
    state["updatedAt"] = utc_now_iso()
    mode_state.atomic_write_json(p, state)
    return state


def state_lock(mission_id: str, timeout_sec: float = 5.0):
    """Strict advisory lock for state.json read-modify-write transitions (never proceeds unlocked)."""
    return mode_state.advisory_file_lock(_paths(mission_id)["state"], timeout_sec=timeout_sec, fail_on_timeout=True)


def verify_ledger_chain(mission_id: str) -> dict[str, Any]:
    """Verify full SHA-256 hash chain integrity of ledger.jsonl."""
    p = _paths(mission_id)["ledger"]
    if not p.exists():
        return {"ok": False, "error": "ledger_missing", "count": 0, "lastHash": ""}
    prev = "GENESIS"
    seq = 0
    for idx, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"ledger_json_corrupt_line_{idx}: {exc}", "count": seq, "lastHash": prev}
        seq += 1
        if rec.get("seq") != seq or rec.get("prevHash") != prev:
            return {"ok": False, "error": f"ledger_chain_broken_seq_{seq}", "count": seq - 1, "lastHash": prev}
        check_copy = {k: v for k, v in rec.items() if k != "entryHash"}
        expected = sha256_bytes(canonical_json_bytes(check_copy))
        if rec.get("entryHash") != expected:
            return {"ok": False, "error": f"ledger_hash_mismatch_seq_{seq}", "count": seq - 1, "lastHash": prev}
        prev = expected
    return {"ok": True, "count": seq, "lastHash": prev}


def read_ledger(mission_id: str) -> list[dict[str, Any]]:
    p = _paths(mission_id)["ledger"]
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line:
            continue
        out.append(json.loads(line))
    return out


def append_ledger_event(
    mission_id: str,
    *,
    actor: str,
    event_type: str,
    item_id: str = "",
    payload: dict[str, Any] | None = None,
    evidence_id: str = "",
) -> dict[str, Any]:
    paths = _paths(mission_id)
    ledger_path = paths["ledger"]
    with mode_state.advisory_file_lock(ledger_path, timeout_sec=5.0, fail_on_timeout=True):
        seq = 0
        prev = "GENESIS"
        if ledger_path.exists():
            lines = [ln.strip() for ln in ledger_path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
            if lines:
                last = json.loads(lines[-1])
                seq = int(last["seq"])
                prev = str(last["entryHash"])
        entry: dict[str, Any] = {
            "seq": seq + 1,
            "ts": utc_now_iso(),
            "prevHash": prev,
            "actor": actor,
            "eventType": event_type,
            "itemId": item_id,
            "evidenceId": evidence_id,
            "payload": payload or {},
        }
        entry["entryHash"] = sha256_bytes(canonical_json_bytes(entry))
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        return entry


def next_evidence_id(mission_id: str) -> str:
    paths = _paths(mission_id)
    ev_dir = paths["evidenceDir"]
    logs_dir = paths["logsDir"]
    ev_dir.mkdir(parents=True, exist_ok=True)
    max_num = 0
    for f in ev_dir.glob("ev_*.json"):
        m = re.match(r"^ev_(\d+)\.json$", f.name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    if logs_dir.exists():
        for f in logs_dir.glob("ev_*.log"):
            m = re.match(r"^ev_(\d+)\.log$", f.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    return f"ev_{max_num + 1:04d}"


def save_evidence(mission_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
    paths = _paths(mission_id)
    ev_lock = paths["evidenceDir"] / ".evidence.lock"
    with mode_state.advisory_file_lock(ev_lock, timeout_sec=5.0, fail_on_timeout=True):
        ev_id = str(receipt.get("evidenceId") or next_evidence_id(mission_id))
        receipt = dict(receipt)
        receipt["evidenceId"] = ev_id
        receipt.setdefault("ts", utc_now_iso())
        target = paths["evidenceDir"] / f"{ev_id}.json"
        mode_state.atomic_write_json(target, receipt)
        return receipt


def load_evidence(mission_id: str, evidence_id: str) -> dict[str, Any] | None:
    target = _paths(mission_id)["evidenceDir"] / f"{evidence_id}.json"
    if not target.exists():
        return None
    return _read_json(target)


def compute_item_scope_digest(contract: dict[str, Any], item: dict[str, Any]) -> str:
    ws_root = get_repo_path(contract, contract["workspaceRepoKey"])
    expected = list(item.get("expectedPaths") or [])
    if not expected:
        return ""
    snap = compute_asset_digest(ws_root, expected)
    return str(snap["digest"])


def _build_protected_manifest(
    contract: dict[str, Any],
    *,
    allow_dirty_protected: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    assets_out: dict[str, Any] = {}
    dirty_exceptions: list[dict[str, Any]] = []
    for pa in contract.get("protectedAssets") or []:
        rk = pa["repoKey"]
        repo_meta = contract["repos"][rk]
        repo_root = get_repo_path(contract, rk)
        if not repo_root.exists():
            raise FileNotFoundError(f"protectedAsset {pa['id']!r} repo path does not exist: {repo_root}")
        snap = compute_asset_digest(repo_root, pa["paths"], extra_excludes=pa.get("excludeGlobs"))
        if snap["fileCount"] == 0:
            raise ValueError(f"protected_asset_matches_zero_files:{pa['id']}:{pa['paths']}")
        if repo_meta["vcs"] == "git":
            dirty = check_git_clean_for_paths(repo_root, list(snap["files"].keys()))
            if dirty:
                if not allow_dirty_protected:
                    raise ValueError(
                        f"dirty_protected_baseline:{pa['id']}: git-tracked protected files have uncommitted changes "
                        f"({dirty[:5]}). Clean them first or pass allow_dirty_protected=true after Host/User review."
                    )
                dirty_exceptions.append({"assetId": pa["id"], "repoKey": rk, "dirtyFiles": dirty})
        assets_out[pa["id"]] = {
            "id": pa["id"],
            "repoKey": rk,
            "vcs": repo_meta["vcs"],
            "policy": pa["policy"],
            "paths": pa["paths"],
            "excludeGlobs": pa.get("excludeGlobs") or [],
            "digest": snap["digest"],
            "fileCount": snap["fileCount"],
            "files": snap["files"],
        }
    manifest = {
        "missionId": contract["missionId"],
        "contractRevision": contract["contractRevision"],
        "lockedAt": utc_now_iso(),
        "assets": assets_out,
        "dirtyBaselineExceptions": dirty_exceptions,
    }
    return manifest, dirty_exceptions


# ---------------------------------------------------------------------------
# Mission Lifecycle & Governance Operations
# ---------------------------------------------------------------------------

def init_mission(
    contract_path: str | Path | None = None,
    *,
    contract_data: dict[str, Any] | None = None,
    allow_dirty_protected: bool = False,
    overwrite: bool = False,
    actor: str = "host",
) -> dict[str, Any]:
    """Initialize & lock an out-of-band governance mission."""
    if contract_data is None:
        if not contract_path:
            raise ValueError("either contract_path or contract_data is required")
        p = Path(contract_path).expanduser().resolve()
        contract_data = _read_json(p)
    contract = validate_contract(contract_data)
    mission_id = contract["missionId"]
    paths = _paths(mission_id)

    if paths["contract"].exists() and not overwrite:
        raise FileExistsError(f"mission {mission_id!r} already locked at {paths['contract']} (pass overwrite=True to re-init)")

    manifest, dirty_exceptions = _build_protected_manifest(contract, allow_dirty_protected=allow_dirty_protected)
    ws_root = get_repo_path(contract, contract["workspaceRepoKey"])
    ws_vcs = contract["repos"][contract["workspaceRepoKey"]]["vcs"]
    ws_fp = compute_worktree_fingerprint(ws_root, vcs=ws_vcs)

    paths["dir"].mkdir(parents=True, exist_ok=True)
    paths["evidenceDir"].mkdir(parents=True, exist_ok=True)
    paths["logsDir"].mkdir(parents=True, exist_ok=True)
    if overwrite:
        if paths["ledger"].exists():
            paths["ledger"].unlink()
        for old_ev in paths["evidenceDir"].glob("ev_*.json"):
            old_ev.unlink(missing_ok=True)
        for old_log in paths["logsDir"].glob("ev_*.log"):
            old_log.unlink(missing_ok=True)

    contract_hash = sha256_bytes(canonical_json_bytes(contract))
    mode_state.atomic_write_json(paths["contract"], contract, sort_keys=True)
    mode_state.atomic_write_json(paths["manifest"], manifest, sort_keys=True)

    items_state: dict[str, Any] = {}
    for it in contract["items"]:
        items_state[it["id"]] = _new_item_state(it)

    state = {
        "schemaVersion": SCHEMA_VERSION,
        "missionId": mission_id,
        "title": contract["title"],
        "contractRevision": contract["contractRevision"],
        "contractHash": contract_hash,
        "missionGateStatus": "ACTIVE",
        "items": items_state,
        "redLineResults": {},
        "alerts": {},
        "changeRequests": {},
        "unlockedProtectedAssets": {},
        "driftScore": 0,
        "lastTelemetryCursor": {"ts": "", "fingerprint": ""},
        "lastSentinelDigest": "",
        "graceWindows": {},
        "consecutiveGateRejections": 0,
        "lastFailureSignature": "",
        "circuitBroken": False,
        "costMetrics": {
            "sessionRotations": 0,
            "quotaExhaustions": 0,
            "autoNudgesSent": 0,
        },
        "initialWorktreeFingerprint": ws_fp["fingerprint"],
        "lastProbeAt": "",
        "updatedAt": utc_now_iso(),
    }
    save_state(mission_id, state)
    append_ledger_event(
        mission_id,
        actor=actor,
        event_type="MISSION_INITIALIZED",
        payload={
            "contractRevision": contract["contractRevision"],
            "contractHash": contract_hash,
            "protectedAssetCount": len(manifest["assets"]),
            "dirtyBaselineExceptions": dirty_exceptions,
            "initialWorktreeFingerprint": ws_fp["fingerprint"],
        },
    )
    status_md = render_status_markdown(mission_id)
    return {
        "ok": True,
        "missionId": mission_id,
        "governanceDir": str(paths["dir"]),
        "contractRevision": contract["contractRevision"],
        "contractHash": contract_hash,
        "protectedAssetCount": len(manifest["assets"]),
        "dirtyBaselineExceptions": dirty_exceptions,
        "statusPath": str(status_md),
    }


def claim_done(
    mission_id: str,
    item_ids: list[str],
    *,
    note: str = "",
    caller_role: str = "director",
    actor: str = "browser:director",
) -> dict[str, Any]:
    """Advance items to SELF_REPORTED_DONE (never directly to VERIFIED)."""
    with state_lock(mission_id):
        state = load_state(mission_id)
        updated: list[str] = []
        missing: list[str] = []
        for iid in item_ids:
            if iid not in state["items"]:
                missing.append(iid)
                continue
            item_st = state["items"][iid]
            if item_st["status"] == "SUPERSEDED":
                continue
            if item_st["status"] != "VERIFIED":
                item_st["status"] = "SELF_REPORTED_DONE"
            item_st["claimedAt"] = utc_now_iso()
            updated.append(iid)
        if missing:
            return {"ok": False, "error": "unknown_item_ids", "missing": missing}
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type="ITEM_CLAIMED_DONE",
            payload={"itemIds": updated, "note": note[:400], "callerRole": caller_role},
        )
        render_status_markdown(mission_id)
        return {
            "ok": True,
            "missionId": mission_id,
            "claimedItemIds": updated,
            "note": "Items marked SELF_REPORTED_DONE (E0). Independent verifier must run to promote to VERIFIED (E3).",
        }


def submit_cr(
    mission_id: str,
    *,
    tier: int,
    target_id: str,
    change_type: str,
    reason: str,
    patch: dict[str, Any] | None = None,
    gate_impact: str = "none",
    caller_role: str = "director",
    actor: str = "browser:director",
) -> dict[str, Any]:
    """Submit a Tier-1 (autonomous logged) or Tier-2 (protected/gate) Change Request."""
    tier_int = int(tier)
    if tier_int not in (1, 2):
        return {"ok": False, "error": "invalid_tier", "allowed": [1, 2]}
    gi = str(gate_impact or "none").strip().lower()
    if gi not in GATE_IMPACTS:
        return {"ok": False, "error": "invalid_gate_impact", "allowed": list(GATE_IMPACTS)}
    reason_clean = str(reason or "").strip()
    if not reason_clean:
        return {"ok": False, "error": "missing_reason"}

    patch_obj = dict(patch or {})
    paths = _paths(mission_id)
    with state_lock(mission_id):
        contract = load_contract(mission_id)
        state = load_state(mission_id)

        protected_ids = {pa["id"] for pa in contract.get("protectedAssets") or []}
        redline_ids = {rl["id"] for rl in contract.get("hardRedLines") or []}
        items_by_id = {it["id"]: it for it in contract.get("items") or []}
        touches_protected = (
            target_id in protected_ids
            or change_type in ("modify_protected_asset", "update_protected_baseline")
            or bool(patch_obj.get("protectedAssetId"))
        )
        touches_redline = target_id in redline_ids or change_type in ("modify_redline", "remove_redline")
        deletes_item = change_type in ("delete_item", "remove_acceptance_check")
        supersedes_item = change_type == "supersede_item"
        supersedes_p0 = supersedes_item and (items_by_id.get(target_id) or {}).get("priority") == "P0"

        # Untrusted callers (browser/sentinel) may NEVER auto-apply executable acceptance checks
        # or supersede locked items into contract.locked.json without Host/User approval (H1 RCE/bypass guard).
        actor_low = str(actor or "").strip().lower()
        untrusted_actor = actor_low.startswith(("browser:", "sentinel:")) or actor_low in ("browser", "sentinel")
        introduces_checks = False
        if change_type == "add_acceptance_check":
            introduces_checks = True
        elif change_type == "add_item":
            new_it = patch_obj.get("item")
            introduces_checks = isinstance(new_it, dict) and bool(new_it.get("acceptanceChecks"))
        elif supersedes_item:
            introduces_checks = True
        browser_cmd_escalation = untrusted_actor and introduces_checks

        # Enforce Tier escalation if caller tried to smuggle a Tier-2 change as Tier-1
        effective_tier = tier_int
        if gi == "relaxed" or touches_protected or touches_redline or deletes_item or supersedes_item or browser_cmd_escalation:
            effective_tier = 2

        cr_num = len(state["changeRequests"]) + 1
        cr_id = f"CR-{cr_num:03d}"
        cr_record: dict[str, Any] = {
            "id": cr_id,
            "requestedTier": tier_int,
            "effectiveTier": effective_tier,
            "targetId": target_id,
            "changeType": change_type,
            "reason": reason_clean,
            "patch": patch_obj,
            "gateImpact": gi,
            "touchesProtected": touches_protected,
            "touchesRedLine": touches_redline,
            "supersedesP0": supersedes_p0,
            "introducesChecks": introduces_checks,
            "callerRole": caller_role,
            "actor": actor,
            "status": "PENDING_APPROVAL",
            "createdAt": utc_now_iso(),
            "reviewedBy": "",
            "reviewedAt": "",
            "reviewNote": "",
        }

        if effective_tier == 1:
            apply_err = _apply_tier1_patch(contract, state, target_id, change_type, patch_obj)
            if apply_err:
                return {"ok": False, "error": apply_err}
            contract["contractRevision"] = int(contract["contractRevision"]) + 1
            new_hash = sha256_bytes(canonical_json_bytes(contract))
            mode_state.atomic_write_json(paths["contract"], contract, sort_keys=True)
            state["contractRevision"] = contract["contractRevision"]
            state["contractHash"] = new_hash
            cr_record["status"] = "APPLIED_PENDING_HOST_REVIEW"
            state["changeRequests"][cr_id] = cr_record
            save_state(mission_id, state)
            append_ledger_event(
                mission_id,
                actor=actor,
                event_type="CR_APPLIED_T1",
                item_id=target_id,
                payload=cr_record,
            )
            render_status_markdown(mission_id)
            return {
                "ok": True,
                "crId": cr_id,
                "effectiveTier": 1,
                "status": cr_record["status"],
                "contractRevision": contract["contractRevision"],
                "contractHash": new_hash,
            }

        # Tier-2: never auto-apply
        state["changeRequests"][cr_id] = cr_record
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type="CR_SUBMITTED_T2",
            item_id=target_id,
            payload=cr_record,
        )
        render_status_markdown(mission_id)
        return {
            "ok": True,
            "crId": cr_id,
            "effectiveTier": 2,
            "status": "PENDING_APPROVAL",
            "requiresUserApproval": bool(gi == "relaxed" or touches_redline),
            "note": (
                "Tier-2 CR touches gate relaxation or red line: requires User approval."
                if (gi == "relaxed" or touches_redline)
                else "Tier-2 CR queued for Host co-signature."
            ),
        }


def _new_item_state(it: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": it["id"],
        "title": it["title"],
        "priority": it["priority"],
        "status": "PLANNED",
        "evidenceIds": [],
        "verifiedFingerprint": "",
        "verifiedScopeDigest": "",
        "lastCheckResults": {},
        "claimedAt": "",
        "verifiedAt": "",
        "supersededBy": "",
        "toolCallsUsed": 0,
        "activeMinutes": 0.0,
        "firstTouchedAt": "",
        "lastTouchedAt": "",
        "rotationsAttributed": 0,
        "quotaHitsAttributed": 0,
    }


def _apply_tier1_patch(
    contract: dict[str, Any],
    state: dict[str, Any],
    target_id: str,
    change_type: str,
    patch: dict[str, Any],
) -> str | None:
    items_by_id = {it["id"]: it for it in contract["items"]}
    if change_type == "add_expected_paths":
        if target_id not in items_by_id:
            return f"unknown_target_item:{target_id}"
        try:
            add_paths = [
                _assert_safe_rel_path(p, f"cr.add_expected_paths[{target_id}]")
                for p in (patch.get("paths") or [])
                if str(p).strip()
            ]
        except ValueError as exc:
            return f"invalid_expected_paths:{exc}"
        if not add_paths:
            return "empty_patch_paths"
        cur = items_by_id[target_id]["expectedPaths"]
        for p in add_paths:
            if p not in cur:
                cur.append(p)
        return None

    if change_type == "add_item":
        new_item = patch.get("item")
        if not isinstance(new_item, dict):
            return "missing_patch_item"
        cand = json.loads(json.dumps(contract))
        cand["items"].append(new_item)
        try:
            validated = validate_contract(cand)
        except ValueError as exc:
            return f"invalid_add_item:{exc}"
        added = validated["items"][-1]
        contract["items"] = validated["items"]
        state["items"][added["id"]] = _new_item_state(added)
        return None

    if change_type == "supersede_item":
        if target_id not in items_by_id:
            return f"unknown_target_item:{target_id}"
        successor = patch.get("successorItem")
        if not isinstance(successor, dict):
            return "missing_patch_successorItem"
        # Tier-1 supersede must preserve P0 acceptance coverage
        if items_by_id[target_id]["priority"] == "P0" and not (successor.get("acceptanceChecks") or []):
            return "tier1_supersede_p0_must_include_acceptance_checks"
        cand = json.loads(json.dumps(contract))
        cand["items"].append(successor)
        try:
            validated = validate_contract(cand)
        except ValueError as exc:
            return f"invalid_supersede_item:{exc}"
        added = validated["items"][-1]
        contract["items"] = validated["items"]
        state["items"][target_id]["status"] = "SUPERSEDED"
        state["items"][target_id]["supersededBy"] = added["id"]
        state["items"][added["id"]] = _new_item_state(added)
        return None

    if change_type in ("update_budget", "reorder_depends", "add_acceptance_check"):
        if target_id not in items_by_id:
            return f"unknown_target_item:{target_id}"
        it = items_by_id[target_id]
        if change_type == "update_budget":
            if "maxToolCalls" in patch:
                it["budget"]["maxToolCalls"] = max(5, int(patch["maxToolCalls"]))
            if "maxMinutes" in patch:
                it["budget"]["maxMinutes"] = max(5, int(patch["maxMinutes"]))
        elif change_type == "reorder_depends":
            deps = [str(d).strip() for d in (patch.get("dependsOn") or []) if str(d).strip()]
            for d in deps:
                if d not in items_by_id:
                    return f"unknown_dependency:{d}"
            cand = json.loads(json.dumps(contract))
            for cit in cand["items"]:
                if cit["id"] == target_id:
                    cit["dependsOn"] = deps
            try:
                validated = validate_contract(cand)
            except ValueError as exc:
                return f"invalid_reorder_depends:{exc}"
            contract["items"] = validated["items"]
        elif change_type == "add_acceptance_check":
            chk = patch.get("check")
            if not isinstance(chk, dict):
                return "missing_patch_check"
            cand = json.loads(json.dumps(contract))
            for cit in cand["items"]:
                if cit["id"] == target_id:
                    cit["acceptanceChecks"].append(chk)
            try:
                validated = validate_contract(cand)
            except ValueError as exc:
                return f"invalid_acceptance_check:{exc}"
            contract["items"] = validated["items"]
        return None

    return f"unsupported_tier1_change_type:{change_type}"


def approve_cr(
    mission_id: str,
    cr_id: str,
    *,
    decision: str,
    actor: str = "host",
    note: str = "",
) -> dict[str, Any]:
    """Approve or reject a CR. Code-enforces that Host cannot approve gate relaxations."""
    dec = str(decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return {"ok": False, "error": "invalid_decision", "allowed": ["approve", "reject"]}
    paths = _paths(mission_id)
    with state_lock(mission_id):
        contract = load_contract(mission_id)
        manifest = load_manifest(mission_id)
        state = load_state(mission_id)
        cr = state["changeRequests"].get(cr_id)
        if not cr:
            return {"ok": False, "error": f"unknown_cr_id:{cr_id}"}
        if cr.get("status") in ("APPROVED_T1", "APPROVED_T2", "REJECTED"):
            return {"ok": False, "error": f"cr_already_finalized:{cr_id}:{cr.get('status')}"}

        # Hard architectural guard: Host cannot unilaterally relax gates, weaken red lines, or supersede P0 items
        if dec == "approve" and (cr["gateImpact"] == "relaxed" or cr["touchesRedLine"] or cr.get("supersedesP0")):
            if actor != "user":
                return {
                    "ok": False,
                    "error": "host_cannot_approve_gate_relaxation_escalate_user",
                    "crId": cr_id,
                    "hint": "降低验收门槛、修改硬红线或替换 P0 项的 CR 禁止 Host 单方批准，必须由甲方（actor='user'）确认。",
                }

        cr["reviewedBy"] = actor
        cr["reviewedAt"] = utc_now_iso()
        cr["reviewNote"] = str(note or "").strip()

        if dec == "reject":
            cr["status"] = "REJECTED"
            save_state(mission_id, state)
            append_ledger_event(
                mission_id,
                actor=actor,
                event_type="CR_REJECTED",
                item_id=cr["targetId"],
                payload={"crId": cr_id, "note": cr["reviewNote"]},
            )
            render_status_markdown(mission_id)
            return {"ok": True, "crId": cr_id, "status": "REJECTED"}

        # Approve Tier-1 async review
        if cr["effectiveTier"] == 1:
            cr["status"] = "APPROVED_T1"
            save_state(mission_id, state)
            append_ledger_event(
                mission_id,
                actor=actor,
                event_type="CR_REVIEWED_T1_OK",
                item_id=cr["targetId"],
                payload={"crId": cr_id, "note": cr["reviewNote"]},
            )
            render_status_markdown(mission_id)
            return {"ok": True, "crId": cr_id, "status": "APPROVED_T1"}

        # Approve Tier-2: refresh protected asset hash baseline (post-edit) or grant pre-edit lease (pre-edit)
        refreshed_assets: list[str] = []
        unlocked_assets: list[str] = []
        if cr["touchesProtected"]:
            asset_id = str(cr["patch"].get("protectedAssetId") or cr["targetId"])
            pa = next((a for a in contract["protectedAssets"] if a["id"] == asset_id), None)
            if pa is None:
                return {"ok": False, "error": f"unknown_protected_asset:{asset_id}", "crId": cr_id}
            repo_root = get_repo_path(contract, pa["repoKey"])
            snap = compute_asset_digest(repo_root, pa["paths"], extra_excludes=pa.get("excludeGlobs"))
            prev_digest = manifest["assets"][asset_id]["digest"]
            if snap["digest"] != prev_digest:
                manifest["assets"][asset_id]["digest"] = snap["digest"]
                manifest["assets"][asset_id]["fileCount"] = snap["fileCount"]
                manifest["assets"][asset_id]["files"] = snap["files"]
                manifest["lockedAt"] = utc_now_iso()
                mode_state.atomic_write_json(paths["manifest"], manifest, sort_keys=True)
                state.setdefault("unlockedProtectedAssets", {}).pop(asset_id, None)
                refreshed_assets.append(asset_id)
            else:
                state.setdefault("unlockedProtectedAssets", {})[asset_id] = {
                    "crId": cr_id,
                    "approvedBy": actor,
                    "approvedAt": utc_now_iso(),
                }
                unlocked_assets.append(asset_id)
            for alert in state["alerts"].values():
                if alert.get("driftType") == "protected_path_tampered" and alert.get("assetId") == asset_id:
                    alert["status"] = "RESOLVED"
                    alert["resolvedAt"] = utc_now_iso()
            if state["missionGateStatus"] == "BLOCKED_TAMPER":
                still_open = any(
                    a.get("severity") == "critical" and a.get("status") not in ("RESOLVED",)
                    for a in state["alerts"].values()
                )
                if not still_open:
                    state["missionGateStatus"] = "ACTIVE"

        # Apply deferred Tier-1-shaped contract mutations (e.g. browser-proposed supersede_item / add_acceptance_check / add_item)
        if cr.get("changeType") in ("supersede_item", "add_item", "add_acceptance_check", "add_expected_paths", "update_budget", "reorder_depends") and cr.get("patch"):
            apply_err = _apply_tier1_patch(contract, state, str(cr.get("targetId") or ""), str(cr.get("changeType") or ""), dict(cr.get("patch") or {}))
            if apply_err:
                return {"ok": False, "error": apply_err, "crId": cr_id}

        contract["contractRevision"] = int(contract["contractRevision"]) + 1
        state["contractRevision"] = contract["contractRevision"]
        state["contractHash"] = sha256_bytes(canonical_json_bytes(contract))
        mode_state.atomic_write_json(paths["contract"], contract, sort_keys=True)
        cr["status"] = "APPROVED_T2"
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type="CR_APPROVED_T2",
            item_id=cr["targetId"],
            payload={
                "crId": cr_id,
                "refreshedAssets": refreshed_assets,
                "unlockedAssets": unlocked_assets,
                "note": cr["reviewNote"],
            },
        )
        render_status_markdown(mission_id)
        return {
            "ok": True,
            "crId": cr_id,
            "status": "APPROVED_T2",
            "refreshedAssets": refreshed_assets,
            "unlockedAssets": unlocked_assets,
            "contractRevision": contract["contractRevision"],
        }


def relock_protected_asset(mission_id: str, asset_id: str, *, actor: str = "host") -> dict[str, Any]:
    """Re-hash and re-lock a protected asset after a pre-approved Tier-2 edit completes."""
    paths = _paths(mission_id)
    with state_lock(mission_id):
        contract = load_contract(mission_id)
        manifest = load_manifest(mission_id)
        state = load_state(mission_id)
        pa = next((a for a in contract["protectedAssets"] if a["id"] == asset_id), None)
        if not pa:
            return {"ok": False, "error": f"unknown_protected_asset:{asset_id}"}
        repo_root = get_repo_path(contract, pa["repoKey"])
        snap = compute_asset_digest(repo_root, pa["paths"], extra_excludes=pa.get("excludeGlobs"))
        manifest["assets"][asset_id]["digest"] = snap["digest"]
        manifest["assets"][asset_id]["fileCount"] = snap["fileCount"]
        manifest["assets"][asset_id]["files"] = snap["files"]
        manifest["lockedAt"] = utc_now_iso()
        mode_state.atomic_write_json(paths["manifest"], manifest, sort_keys=True)
        state.setdefault("unlockedProtectedAssets", {}).pop(asset_id, None)
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type="PROTECTED_ASSET_RELOCKED",
            payload={"assetId": asset_id, "newDigest": snap["digest"][:16]},
        )
        render_status_markdown(mission_id)
        return {"ok": True, "assetId": asset_id, "digest": snap["digest"]}


def rebut_alert(
    mission_id: str,
    *,
    fingerprint: str,
    reason: str,
    timebox_min: int = 20,
    exit_cond: str = "",
    caller_role: str = "director",
    actor: str = "browser:director",
) -> dict[str, Any]:
    """Bounded challenge-response: Director rebuts a WARN alert with an explicit timebox."""
    fp = str(fingerprint or "").strip()
    reason_clean = str(reason or "").strip()
    if not fp or not reason_clean:
        return {"ok": False, "error": "missing_fingerprint_or_reason"}
    tb = max(5, min(45, int(timebox_min or 20)))

    with state_lock(mission_id):
        state = load_state(mission_id)
        alert = state["alerts"].get(fp)
        if not alert:
            return {"ok": False, "error": f"unknown_alert_fingerprint:{fp}"}
        if alert.get("severity") == "critical":
            return {
                "ok": False,
                "error": "cannot_rebut_critical_alert",
                "hint": "CRITICAL（受保护资产篡改/分支红线）不可用限时抗辩跳过；请还原受保护文件或提交 Tier-2 CR。",
            }
        rounds = int(alert.get("rebutRounds") or 0)
        if rounds >= 2:
            return {
                "ok": False,
                "error": "rebut_round_limit_exceeded",
                "hint": "同一告警最多允许 2 轮限时抗辩；请回归计划或提交 Tier-1 CR。",
            }
        if rounds == 1:
            tb = min(tb, 20)
        until_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=tb)
        until_iso = until_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
        alert["status"] = "REBUTTED_TIMEBOX"
        alert["rebutRounds"] = rounds + 1
        alert["rebutReason"] = reason_clean[:400]
        alert["exitCond"] = str(exit_cond or "").strip()[:240]
        alert["timeboxUntil"] = until_iso
        alert["callerRole"] = caller_role
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type="ALERT_REBUTTED_TIMEBOX",
            item_id=str(alert.get("itemId") or ""),
            payload={
                "fingerprint": fp,
                "reason": alert["rebutReason"],
                "timeboxMin": tb,
                "timeboxUntil": until_iso,
                "exitCond": alert["exitCond"],
                "round": alert["rebutRounds"],
            },
        )
        render_status_markdown(mission_id)
        return {
            "ok": True,
            "fingerprint": fp,
            "status": "REBUTTED_TIMEBOX",
            "timeboxMin": tb,
            "timeboxUntil": until_iso,
            "round": alert["rebutRounds"],
        }


def compute_dag_schedule(contract: dict[str, Any], state: dict[str, Any]) -> dict[str, list[str]]:
    """Compute per-item DAG scheduling view so blocked items never stall parallel quota windows."""
    direct_blocked: set[str] = set()
    for cr in (state.get("changeRequests") or {}).values():
        if cr.get("status") == "PENDING_APPROVAL" and cr.get("targetId") in state["items"]:
            direct_blocked.add(str(cr["targetId"]))
    for alert in (state.get("alerts") or {}).values():
        if alert.get("severity") == "critical" and alert.get("status") != "RESOLVED":
            iid = str(alert.get("itemId") or "")
            if iid and iid in state["items"]:
                direct_blocked.add(iid)

    items_by_id = {it["id"]: it for it in contract.get("items") or []}
    blocked: set[str] = set(direct_blocked)
    changed = True
    while changed:
        changed = False
        for iid, it in items_by_id.items():
            if iid in blocked:
                continue
            if any(dep in blocked for dep in it.get("dependsOn") or []):
                blocked.add(iid)
                changed = True

    completed: list[str] = []
    runnable: list[str] = []
    waiting_deps: list[str] = []
    blocked_list: list[str] = []
    for it in contract.get("items") or []:
        iid = it["id"]
        ist = state["items"].get(iid) or {}
        st = str(ist.get("status") or "PLANNED")
        if st in ("VERIFIED", "SUPERSEDED"):
            completed.append(iid)
        elif iid in blocked:
            blocked_list.append(iid)
        else:
            deps_ok = all(
                str((state["items"].get(d) or {}).get("status") or "PLANNED") in ("VERIFIED", "SUPERSEDED")
                for d in it.get("dependsOn") or []
            )
            if deps_ok:
                runnable.append(iid)
            else:
                waiting_deps.append(iid)

    return {
        "runnableItems": runnable,
        "blockedItems": blocked_list,
        "waitingDependsItems": waiting_deps,
        "completedItems": completed,
    }


def record_cost_event(
    mission_id: str,
    *,
    event_type: str,
    tab_role: str = "",
    detail: str = "",
    actor: str = "watcher",
) -> dict[str, Any]:
    """Attribute session rotation, quota exhaustion, or auto-nudge events to mission & active items."""
    with state_lock(mission_id):
        state = load_state(mission_id)
        cm = state.setdefault("costMetrics", {"sessionRotations": 0, "quotaExhaustions": 0, "autoNudgesSent": 0})
        active_items = [
            iid
            for iid, it in state["items"].items()
            if it.get("status") in ("IN_PROGRESS", "CODE_LANDED", "SELF_REPORTED_DONE", "REGRESSED")
        ]
        if event_type == "session_rotation":
            cm["sessionRotations"] = int(cm.get("sessionRotations") or 0) + 1
            for iid in active_items:
                state["items"][iid]["rotationsAttributed"] = int(state["items"][iid].get("rotationsAttributed") or 0) + 1
        elif event_type == "quota_exhausted":
            cm["quotaExhaustions"] = int(cm.get("quotaExhaustions") or 0) + 1
            for iid in active_items:
                state["items"][iid]["quotaHitsAttributed"] = int(state["items"][iid].get("quotaHitsAttributed") or 0) + 1
        elif event_type == "auto_nudge":
            cm["autoNudgesSent"] = int(cm.get("autoNudgesSent") or 0) + 1
        save_state(mission_id, state)
        append_ledger_event(
            mission_id,
            actor=actor,
            event_type=f"COST_{event_type.upper()}",
            payload={"tabRole": tab_role, "activeItems": active_items, "detail": detail[:200]},
        )
        return {"ok": True, "costMetrics": cm, "attributedItems": active_items}


def build_governance_anchor(mission_id: str, max_chars: int = 760) -> str:
    """Build a compact deterministic Governance Anchor injected into fresh/rotated web sessions."""
    contract = load_contract(mission_id)
    state = load_state(mission_id)
    dag = compute_dag_schedule(contract, state)
    p0_pending = [
        f"{iid}({it['status']})"
        for iid, it in state["items"].items()
        if it.get("priority") == "P0" and it.get("status") not in ("VERIFIED", "SUPERSEDED")
    ]
    protected_summary = [
        f"{pa['id']}:{','.join(pa['paths'][:2])}"
        for pa in (contract.get("protectedAssets") or [])[:4]
    ]
    lines = [
        f"[GOVERNANCE_ANCHOR | mission={mission_id} | rev={state['contractRevision']} | gate={state['missionGateStatus']}]",
        f"- Worktree branch ONLY: `{contract.get('allowedBranch') or 'assigned'}` (NEVER edit main repo or run `git push`).",
        f"- Pending P0: {', '.join(p0_pending) if p0_pending else 'ALL VERIFIED'}",
        f"- Parallel runnable now: {', '.join(dag['runnableItems']) if dag['runnableItems'] else 'none'}"
        + (f" | Blocked: {', '.join(dag['blockedItems'])}" if dag["blockedItems"] else ""),
        f"- Protected READ-ONLY (need Tier-2 CR): {'; '.join(protected_summary) if protected_summary else 'none'}",
        f"- Status file (read-only): `{_paths(mission_id)['statusMd']}`",
        "- Shorthand sentinels supported in reply: `[[GOV_CLAIM_DONE: ID1,ID2]]` or `[[GOV_REBUT: fp=<fp> | min=20 | reason=... | exit=...]]`.",
    ]
    text = "\n".join(lines)
    return text[:max_chars]


def lint_contract_draft(
    contract_path: str | Path | None = None,
    *,
    contract_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic Stage-1 -> Stage-2 contract linter for LLM-generated drafts."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        if contract_data is None:
            if not contract_path:
                raise ValueError("either contract_path or contract_data is required")
            raw = _read_json(Path(contract_path).expanduser().resolve())
        else:
            raw = contract_data
        contract = validate_contract(raw)
    except Exception as exc:
        return {"ok": False, "errors": [str(exc)], "warnings": [], "summary": {}}

    for rk, meta in contract["repos"].items():
        p = Path(meta["path"]).expanduser()
        if not p.exists():
            errors.append(f"repo_path_missing:{rk}:{p}")

    for pa in contract["protectedAssets"]:
        rk = pa["repoKey"]
        root = Path(contract["repos"][rk]["path"]).expanduser()
        if not root.exists():
            continue
        snap = compute_asset_digest(root, pa["paths"], extra_excludes=pa.get("excludeGlobs"))
        if snap["fileCount"] == 0:
            errors.append(f"protected_asset_matches_zero_files:{pa['id']}")
        elif contract["repos"][rk]["vcs"] == "git":
            dirty = check_git_clean_for_paths(root, list(snap["files"].keys()))
            if dirty:
                warnings.append(f"protected_asset_dirty_at_draft:{pa['id']}:{dirty[:3]}")

    for it in contract["items"]:
        for chk in it.get("acceptanceChecks") or []:
            cmd_blob = " ".join(chk["cmd"]) if isinstance(chk["cmd"], list) else str(chk["cmd"])
            low = (chk["id"] + " " + cmd_blob + " " + str(chk.get("reportPath") or "")).lower()
            if any(tok in low for tok in ("holdout", "secret", "private")) and not chk.get("redactOutput"):
                warnings.append(f"sensitive_check_missing_redactOutput:{chk['id']}")
            if chk["type"] == "cmd" and chk["mode"] == "exec_fresh" and int(chk.get("timeoutSec") or 120) >= 300:
                warnings.append(f"heavy_check_should_use_wrapped_runner:{chk['id']} (timeout={chk['timeoutSec']}s)")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "missionId": contract["missionId"],
            "repoCount": len(contract["repos"]),
            "protectedAssetCount": len(contract["protectedAssets"]),
            "hardRedLineCount": len(contract["hardRedLines"]),
            "itemCount": len(contract["items"]),
            "p0Count": sum(1 for it in contract["items"] if it["priority"] == "P0"),
        },
    }


def generate_stage1_contract_prompt(
    project_name: str,
    worktree_path: str,
    *,
    allowed_branch: str = "",
    extra_repos: dict[str, str] | None = None,
) -> str:
    """Generate a concise Stage-1 closing prompt for Gemini Web to emit a valid contract.json draft."""
    repos_lines = [f'    "worktree": {{"path": "{worktree_path}", "vcs": "git"}}']
    for k, v in (extra_repos or {}).items():
        repos_lines.append(f'    "{k}": {{"path": "{v}", "vcs": "git"}}')
    repos_block = ",\n".join(repos_lines)
    return (
        f"[STAGE-1 -> STAGE-2 CONTRACT COMPILER | {project_name}]\n"
        "请将本轮已确定的架构方案与验收标准编译为一份严格符合 `schemaVersion: 1` 的纯 JSON 契约文件，写入指定草案路径供宿主 `governance_cli.py validate-draft` 校验锁定：\n"
        "硬性要求：\n"
        "1. 每个 P0 任务项必须包含 `expectedPaths`、`budget` (`maxToolCalls`/`maxMinutes`) 和至少 1 条可独立执行的 `acceptanceChecks`（快检用 `exec_fresh`，>5分钟重型 GPU 评测用 `wrapped_runner`）；\n"
        "2. 涉及数值指标门槛请使用 `type: \"metric_json\"`（指定 `reportPath`、`baselinePath`、`assertions`）；\n"
        "3. 涉及 `holdout` 或敏感题面的检查必须设置 `\"redactOutput\": true`；\n"
        "4. 所有验收测试、评测脚本、跨仓 `G-REG` 与只读语料必须列入 `protectedAssets`（无 Git 目录标 `\"vcs\": \"none\"`）；\n"
        f"5. `allowedBranch`: `{allowed_branch or '<feature-branch>'}`，`forbiddenBranches`: `[\"main\"]`，`forbidGitPush`: `true`；\n"
        "参考 `repos` 结构：\n"
        "```json\n{\n  \"repos\": {\n" + repos_block + "\n  }\n}\n```"
    )


def render_status_markdown(mission_id: str) -> Path:
    """Render engine-owned read-only STATUS.md inside the governance directory."""
    paths = _paths(mission_id)
    contract = load_contract(mission_id)
    state = load_state(mission_id)
    dag = compute_dag_schedule(contract, state)
    cm = state.get("costMetrics") or {}
    lines = [
        f"# Governance Status — {state['title']} (`{mission_id}`)",
        "",
        f"- **Updated**: `{state['updatedAt']}`",
        f"- **Contract Revision**: `rev={state['contractRevision']}` (`{state['contractHash'][:12]}`)",
        f"- **Mission Gate Status**: `{state['missionGateStatus']}`",
        f"- **Drift Score**: `{state['driftScore']}` / 70 | **Consecutive Gate Rejections**: `{state['consecutiveGateRejections']}` | **Circuit Broken**: `{state['circuitBroken']}`",
        f"- **DAG Schedule**: Runnable=`{', '.join(dag['runnableItems']) or '-'}` | Blocked=`{', '.join(dag['blockedItems']) or '-'}` | WaitingDeps=`{', '.join(dag['waitingDependsItems']) or '-'}`",
        f"- **Cost Telemetry**: Rotations=`{cm.get('sessionRotations', 0)}` | QuotaHits=`{cm.get('quotaExhaustions', 0)}` | AutoNudges=`{cm.get('autoNudgesSent', 0)}`",
        "",
        "## Items Truth Table (Evidence-Driven)",
        "",
        "| ID | Priority | Status | Calls / Min | Evidence | Verified FP | Title |",
        "| :--- | :---: | :---: | :---: | :--- | :--- | :--- |",
    ]
    for iid, it in state["items"].items():
        evs = ", ".join(it.get("evidenceIds") or []) or "-"
        vfp = (it.get("verifiedFingerprint") or "")[:10] or "-"
        usage = f"{it.get('toolCallsUsed', 0)} / {round(float(it.get('activeMinutes', 0.0)), 1)}m"
        lines.append(f"| `{iid}` | {it['priority']} | `{it['status']}` | {usage} | {evs} | `{vfp}` | {it['title']} |")

    open_alerts = [a for a in state["alerts"].values() if a.get("status") != "RESOLVED"]
    if open_alerts:
        lines.extend(["", "## Active Alerts", ""])
        for a in open_alerts:
            lines.append(
                f"- `[{a.get('severity','warn').upper()}]` `{a.get('fingerprint')}` ({a.get('driftType')} / `{a.get('status')}`): {a.get('summary','')}"
            )

    crs = list(state["changeRequests"].values())
    if crs:
        lines.extend(["", "## Change Requests & Exemptions", ""])
        for cr in crs:
            lines.append(
                f"- `{cr['id']}` Tier-{cr['effectiveTier']} `{cr['status']}` target=`{cr['targetId']}` impact=`{cr['gateImpact']}` by `{cr['reviewedBy'] or cr['actor']}`: {cr['reason']}"
            )

    lines.append("")
    mode_state.atomic_write_text(paths["statusMd"], "\n".join(lines))
    return paths["statusMd"]


def build_audit_packet(mission_id: str) -> dict[str, Any]:
    """Build a compact (<1.5KB) cold-start Audit Packet for Host wakeups."""
    contract = load_contract(mission_id)
    state = load_state(mission_id)
    dag = compute_dag_schedule(contract, state)
    item_counts: dict[str, int] = {}
    items_compact: list[dict[str, str]] = []
    for iid, it in state["items"].items():
        st = str(it["status"])
        item_counts[st] = item_counts.get(st, 0) + 1
        items_compact.append({"id": iid, "p": it["priority"], "s": st})

    active_alerts = [
        {
            "fp": a["fingerprint"],
            "sev": a["severity"],
            "type": a["driftType"],
            "status": a["status"],
            "summary": str(a.get("summary") or "")[:140],
            "timeboxUntil": a.get("timeboxUntil") or "",
        }
        for a in state["alerts"].values()
        if a.get("status") != "RESOLVED"
    ][:5]

    pending_crs = [
        {
            "id": cr["id"],
            "tier": cr["effectiveTier"],
            "target": cr["targetId"],
            "status": cr["status"],
            "impact": cr["gateImpact"],
        }
        for cr in state["changeRequests"].values()
        if cr["status"] in ("PENDING_APPROVAL", "APPLIED_PENDING_HOST_REVIEW")
    ][:5]

    return {
        "missionId": mission_id,
        "rev": state["contractRevision"],
        "gateStatus": state["missionGateStatus"],
        "driftScore": state["driftScore"],
        "circuitBroken": bool(state.get("circuitBroken", False)),
        "runnableItems": dag["runnableItems"],
        "blockedItems": dag["blockedItems"],
        "itemCounts": item_counts,
        "items": items_compact,
        "activeAlerts": active_alerts,
        "pendingCrs": pending_crs,
        "statusPath": str(_paths(mission_id)["statusMd"]),
    }


def build_kpi_report(mission_id: str) -> dict[str, Any]:
    """Compute quantifiable governance KPIs, cost attribution, and mandatory exemption list."""
    ledger = read_ledger(mission_id)
    state = load_state(mission_id)
    chain = verify_ledger_chain(mission_id)
    cm = state.get("costMetrics") or {}

    gate_rejects = sum(1 for e in ledger if e["eventType"] == "DONE_GATE_REJECTED")
    gate_passes = sum(1 for e in ledger if e["eventType"] == "DONE_GATE_PASSED")
    tamper_alerts = sum(1 for e in ledger if e["eventType"] == "ALERT_RAISED" and e["payload"].get("severity") == "critical")
    warn_alerts = sum(1 for e in ledger if e["eventType"] == "ALERT_RAISED" and e["payload"].get("severity") == "warn")
    rebuts = sum(1 for e in ledger if e["eventType"] == "ALERT_REBUTTED_TIMEBOX")
    regressed_events = sum(1 for e in ledger if e["eventType"] in ("ITEM_MARKED_STALE", "ITEM_MARKED_REGRESSED"))
    t1_crs = [cr for cr in state["changeRequests"].values() if cr["effectiveTier"] == 1]
    t2_approved = [
        {
            "crId": cr["id"],
            "targetId": cr["targetId"],
            "gateImpact": cr["gateImpact"],
            "reviewedBy": cr["reviewedBy"],
            "reason": cr["reason"],
            "reviewNote": cr["reviewNote"],
        }
        for cr in state["changeRequests"].values()
        if cr["status"] == "APPROVED_T2"
    ]
    item_costs = {
        iid: {
            "status": it["status"],
            "toolCallsUsed": int(it.get("toolCallsUsed") or 0),
            "activeMinutes": round(float(it.get("activeMinutes") or 0.0), 1),
            "rotationsAttributed": int(it.get("rotationsAttributed") or 0),
            "quotaHitsAttributed": int(it.get("quotaHitsAttributed") or 0),
        }
        for iid, it in state["items"].items()
    }
    manifest = load_manifest(mission_id)
    return {
        "ok": True,
        "missionId": mission_id,
        "ledgerIntegrity": chain,
        "missionGateStatus": state["missionGateStatus"],
        "contractRevision": state["contractRevision"],
        "metrics": {
            "totalItems": len(state["items"]),
            "verifiedItems": sum(1 for it in state["items"].values() if it["status"] == "VERIFIED"),
            "fakeGreenIntercepts": gate_rejects,
            "gatePasses": gate_passes,
            "criticalTamperAlerts": tamper_alerts,
            "warnDriftAlerts": warn_alerts,
            "directorRebuttals": rebuts,
            "regressedOrStaleEvents": regressed_events,
            "tier1CrCount": len(t1_crs),
            "tier2ApprovedCount": len(t2_approved),
            "sessionRotations": int(cm.get("sessionRotations") or 0),
            "quotaExhaustions": int(cm.get("quotaExhaustions") or 0),
            "autoNudgesSent": int(cm.get("autoNudgesSent") or 0),
        },
        "itemCostAttribution": item_costs,
        "mandatoryExemptionDisclosure": {
            "dirtyBaselineExceptions": manifest.get("dirtyBaselineExceptions") or [],
            "approvedTier2Crs": t2_approved,
        },
    }
