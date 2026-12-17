# -*- coding: utf-8 -*-
"""Route-B / Official API Pluggable Transport Adapter (OpenAI-compatible native Tool Calling).

Design invariants:
  - Zero third-party dependencies (pure Python `urllib.request` + `json`).
  - Explicitly opt-in per slot (`enabled: true`, `allowBrowserCaller: false` by default).
  - Never imports or touches the user's primary browser cookies/profile; only talks to an
    explicitly configured endpoint + API key (official Gemini OpenAI-compat endpoint,
    local LLM gateway, or an isolated-account AIStudio2API Playground instance).
  - Enforces `governance_guard` 0ms pre-write & pre-push checks before executing any local
    tool callback, and writes every tool call into `~/mcp-superassistant/tool-telemetry.jsonl`
    in the exact schema consumed by `governance_probe.py` (INV-5).
  - Built-in 2-strike consecutive HTTP 403 / protocol-error circuit breaker triggering
    automatic ChannelPool failover back to Route-A (`browser_ext`).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

_MCP_DIR = Path(__file__).resolve().parents[1]
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

import mode_state  # noqa: E402
import token_ledger  # noqa: E402
from .base import NetworkSignal, TransportSnapshot  # noqa: E402
from .quota_policy import CooldownState, classify_quota_cooldown  # noqa: E402

_WRITE_TOOL_HINTS = ("edit_project_files", "write_file", "create_file", "patch_file", "delete_file")
_SHELL_TOOL_HINTS = ("run_shell", "run_script", "bash", "exec")
MAX_SESSION_MESSAGES = 120


def _append_telemetry_record(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    ok: bool,
    status: str,
    error: str,
    duration_ms: int,
    telemetry_path: Path | None = None,
    resp_text_bytes: int = 0,
) -> None:
    """Append one standard telemetry JSONL line matching bridge/server.py & governance_probe.py schema."""
    if os.environ.get("WEBCODEX_DISABLE_TELEMETRY", "").strip() == "1":
        return
    target = telemetry_path or (mode_state.get_base_dir() / "tool-telemetry.jsonl")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target_paths: list[str] = []
        if isinstance(arguments.get("path"), str):
            target_paths.append(arguments["path"])
        if isinstance(arguments.get("paths"), list):
            target_paths.extend(str(p) for p in arguments["paths"] if isinstance(p, str))
        if isinstance(arguments.get("items"), list):
            for it in arguments["items"]:
                if isinstance(it, dict) and isinstance(it.get("path"), str):
                    target_paths.append(it["path"])
        if isinstance(arguments.get("changes"), list):
            for ch in arguments["changes"]:
                if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                    target_paths.append(ch["path"])
        arg_bytes = len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) if isinstance(arguments, dict) else 0
        entry: dict[str, Any] = {
            "ts": mode_state._utc_now_iso(),
            "tool": tool_name,
            "duration_ms": int(duration_ms),
            "gap_since_prev_ms": None,
            "status": status,
            "ok": ok,
            "rpc_error_code": None,
            "error_summary": error[:240] if error else "",
            "resp_text_bytes": int(resp_text_bytes),
            "resp_image_count": 0,
            "resp_image_bytes": 0,
            "arg_bytes": arg_bytes,
            "target_paths": target_paths[:20],
            "arg_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
            "source": "openai_compat_api",
        }
        cmd_raw = arguments.get("command") or arguments.get("cmd")
        if isinstance(cmd_raw, str) and cmd_raw.strip():
            entry["cmd_head"] = re.sub(r"\s+", " ", cmd_raw).strip()[:120]
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _extract_sentinel(text: str) -> tuple[str | None, str]:
    raw = str(text or "")
    if "[[SUPERVISOR_DONE]]" in raw:
        return "DONE", ""
    if "[[SUPERVISOR_BLOCKED" in raw:
        idx = raw.find("[[SUPERVISOR_BLOCKED")
        end = raw.find("]]", idx)
        reason = raw[idx:end + 2] if end != -1 else "BLOCKED"
        return "BLOCKED", reason
    return None, ""


class OpenAICompatApiAdapter:
    """WorkerTransportAdapter for OpenAI-compatible Chat Completions with native Tool Calling."""

    adapter_id = "openai_compat_api"
    adapter_kind = "openai_compat_api"

    def __init__(
        self,
        *,
        slot_configs: dict[str, dict[str, Any]] | None = None,
        telemetry_path: Path | None = None,
        guard_write_fn: Callable[[str], dict[str, Any]] | None = None,
        guard_shell_fn: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._slots: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._telemetry_path = telemetry_path
        self._guard_write = guard_write_fn
        self._guard_shell = guard_shell_fn
        if slot_configs:
            for sid, cfg in slot_configs.items():
                self.configure_slot(sid, cfg)

    def manifest(self) -> dict[str, Any]:
        return {
            "id": self.adapter_id,
            "kind": self.adapter_kind,
            "displayName": "OpenAI-Compatible Native Tool-Calling API Adapter",
            "supportsChannels": ["api_playground", "openai_compat"],
            "supportsStreaming": True,
            "supportsFullReply": True,
            "nativeToolCalling": True,
        }

    def configure_slot(self, slot_id: str, cfg: dict[str, Any]) -> None:
        with self._lock:
            self._slots[slot_id] = dict(cfg)
            self._sessions.setdefault(
                slot_id,
                {
                    "messages": [],
                    "turnCount": 0,
                    "lastReply": "",
                    "lastNetwork": NetworkSignal(source="api", phase="idle"),
                    "consecutiveProtoErrors": 0,
                    "circuitBroken": False,
                    "lastError": "",
                    "promptTokens": None,
                },
            )

    def _get_slot_cfg(self, slot_id: str) -> dict[str, Any] | None:
        with self._lock:
            cfg = self._slots.get(slot_id)
            return dict(cfg) if cfg is not None else None

    def _resolve_api_key(self, cfg: dict[str, Any]) -> str:
        env_name = str(cfg.get("apiKeyEnv") or "").strip()
        if env_name:
            return os.environ.get(env_name, "").strip()
        return str(cfg.get("apiKey") or "").strip()

    def list_slots(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for sid, cfg in self._slots.items():
                sess = self._sessions.get(sid, {})
                net: NetworkSignal = sess.get("lastNetwork") or NetworkSignal(source="api", phase="idle")
                out.append(
                    {
                        "slotId": sid,
                        "adapterKind": self.adapter_kind,
                        "channelMode": str(cfg.get("channelMode") or "api_playground"),
                        "model": str(cfg.get("model") or ""),
                        "enabled": bool(cfg.get("enabled", False)),
                        "responsive": not bool(sess.get("circuitBroken", False)),
                        "state": "circuit_breaker" if sess.get("circuitBroken") else ("idle"),
                        "turnCount": int(sess.get("turnCount") or 0),
                        "contextTokens": sess.get("promptTokens"),
                        "network": net.to_dict(),
                    }
                )
            return out

    def inspect(
        self,
        slot_ref: str | int,
        *,
        recent_turns: int = 3,
        summary_only: bool = False,
        include_full_reply: bool = False,
        timeout_sec: float = 15.0,
    ) -> TransportSnapshot:
        sid = str(slot_ref)
        with self._lock:
            cfg = self._slots.get(sid)
            sess = self._sessions.get(sid)
            if cfg is None or sess is None:
                return TransportSnapshot(
                    ok=False,
                    slot_id=sid,
                    adapter_kind="openai_compat_api",
                    channel_mode="api_playground",
                    state="offline_or_crashed",
                    raw={"ok": False, "error": f"unknown_api_slot:{sid}"},
                )
            reply = str(sess.get("lastReply") or "")
            net: NetworkSignal = sess.get("lastNetwork") or NetworkSignal(source="api", phase="idle")
            sentinel, sentinel_reason = _extract_sentinel(reply)
            state = "circuit_breaker" if sess.get("circuitBroken") else (
                "quota_exhausted" if net.http_status == 429 else "idle"
            )
            raw: dict[str, Any] = {
                "ok": True,
                "slotId": sid,
                "adapterKind": self.adapter_kind,
                "channelMode": str(cfg.get("channelMode") or "api_playground"),
                "state": state,
                "busy": False,
                "mcpConnected": True,
                "turnCount": int(sess.get("turnCount") or 0),
                "contextTokens": sess.get("promptTokens"),
                "contextTokenSource": "api_usage" if sess.get("promptTokens") is not None else "",
                "sentinel": sentinel,
                "sentinelReason": sentinel_reason,
                "lastReplyLen": len(reply),
                "lastReplyTail": reply[-300:],
                "fullReplyAvailable": bool(reply),
                "circuitBroken": bool(sess.get("circuitBroken")),
                "consecutiveProtoErrors": int(sess.get("consecutiveProtoErrors") or 0),
                "network": net.to_dict(),
            }
            if not summary_only or include_full_reply:
                raw["lastAssistantReply"] = reply
            return TransportSnapshot.from_raw_inspect(
                raw,
                slot_id=sid,
                adapter_kind="openai_compat_api",
                tab_id=None,
                network=net,
            )

    def _run_governance_check(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        low = tool_name.lower()
        needs_write = any(h in low for h in _WRITE_TOOL_HINTS)
        needs_shell = any(h in low for h in _SHELL_TOOL_HINTS)
        if not needs_write and not needs_shell:
            return {"allowed": True}

        gguard_mod = None
        if (needs_write and self._guard_write is None) or (needs_shell and self._guard_shell is None):
            try:
                import governance_guard as gguard_mod  # type: ignore[no-redef]
            except Exception:
                gguard_mod = None
                # Fail closed if an active governance mission is bound but guard module failed to load
                try:
                    if str(mode_state.load_mode_state().get("missionId") or "").strip():
                        return {
                            "allowed": False,
                            "error": "governance_guard_unavailable",
                            "hint": "Active governance mission requires governance_guard, which could not be imported.",
                        }
                except Exception:
                    return {"allowed": False, "error": "governance_guard_unavailable"}

        # Write-path checks
        if needs_write:
            check_fn = self._guard_write or (gguard_mod.check_write_allowed if gguard_mod else None)
            if check_fn is not None:
                targets: list[str] = []
                for k in ("path", "file_path", "target_path", "relative_path"):
                    if isinstance(arguments.get(k), str) and arguments[k].strip():
                        targets.append(arguments[k])
                for list_k in ("changes", "items"):
                    if isinstance(arguments.get(list_k), list):
                        for ch in arguments[list_k]:
                            if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                                targets.append(ch["path"])
                for t in targets:
                    res = check_fn(t)
                    if not res.get("allowed", True):
                        return res

        # Shell-command checks
        if needs_shell:
            cmd_fn = self._guard_shell or (gguard_mod.check_shell_command_allowed if gguard_mod else None)
            if cmd_fn is not None:
                cmd = str(arguments.get("command") or arguments.get("cmd") or arguments.get("script") or "")
                if cmd:
                    res = cmd_fn(cmd)
                    if not res.get("allowed", True):
                        return res
        return {"allowed": True}

    def _post_chat_completions(
        self,
        *,
        base_url: str,
        api_key: str,
        payload: dict[str, Any],
        timeout_sec: float,
    ) -> tuple[int, dict[str, str], str]:
        url = base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                text = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), resp_headers, text
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            try:
                text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                text = str(exc)
            return int(exc.code), resp_headers, text

    def dispatch(
        self,
        slot_ref: str | int,
        prompt: str,
        *,
        options: dict[str, Any] | None = None,
        timeout_sec: float = 60.0,
    ) -> dict[str, Any]:
        sid = str(slot_ref)
        opts = options if isinstance(options, dict) else {}
        cfg = self._get_slot_cfg(sid)
        if cfg is None:
            return {"ok": False, "error": f"unknown_api_slot:{sid}", "retryable": False}
        if not cfg.get("enabled", False):
            return {"ok": False, "error": f"api_slot_disabled:{sid}", "retryable": False}

        with self._lock:
            sess = self._sessions[sid]
            if sess.get("circuitBroken"):
                return {
                    "ok": False,
                    "error": f"api_slot_circuit_broken:{sid}",
                    "retryable": True,
                    "circuitBroken": True,
                }
            messages = list(sess["messages"])

        base_url = str(cfg.get("baseUrl") or "").strip()
        model = str(opts.get("model") or cfg.get("model") or "").strip()
        if not base_url or not model:
            return {"ok": False, "error": "missing_api_base_url_or_model", "retryable": False}

        system_prompt = str(opts.get("systemPrompt") or cfg.get("systemPrompt") or "").strip()
        if system_prompt and (not messages or messages[0].get("role") != "system"):
            messages.insert(0, {"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        tools = opts.get("tools") if isinstance(opts.get("tools"), list) else None
        tool_executor = opts.get("toolExecutor") if callable(opts.get("toolExecutor")) else None
        max_tool_rounds = max(1, min(12, int(opts.get("maxToolRounds") or 6)))
        api_key = self._resolve_api_key(cfg)

        executed_tools: list[dict[str, Any]] = []
        pending_tool_calls: list[dict[str, Any]] = []
        final_reply = ""
        prompt_tokens: int | None = None
        completed_normally = False

        for _round in range(max_tool_rounds):
            req_payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "stream": False,
            }
            if tools:
                req_payload["tools"] = tools
            req_bytes = len(json.dumps(req_payload, ensure_ascii=False).encode("utf-8"))

            api_t0 = time.monotonic()
            try:
                status, resp_headers, raw_body = self._post_chat_completions(
                    base_url=base_url,
                    api_key=api_key,
                    payload=req_payload,
                    timeout_sec=timeout_sec,
                )
            except Exception as exc:
                net = NetworkSignal(
                    source="api",
                    rpc_method="chat.completions",
                    phase="network_failed",
                    error_message=str(exc),
                    request_size_bytes=req_bytes,
                )
                with self._lock:
                    sess["lastNetwork"] = net
                    sess["lastError"] = str(exc)
                return {"ok": False, "error": f"api_network_error:{exc}", "retryable": True, "network": net.to_dict()}

            retry_after: float | None = None
            if "retry-after" in resp_headers:
                try:
                    retry_after = float(resp_headers["retry-after"])
                except ValueError:
                    retry_after = None

            if status >= 400:
                cd: CooldownState | None = classify_quota_cooldown(
                    http_status=status,
                    message=raw_body[:400],
                    retry_after_sec=retry_after,
                    request_size_bytes=req_bytes,
                )
                net = NetworkSignal(
                    source="api",
                    rpc_method="chat.completions",
                    phase="http_error",
                    http_status=status,
                    retry_after_sec=retry_after,
                    quota_kind=cd.kind if cd else "",
                    quota_detail=raw_body[:240],
                    request_size_bytes=req_bytes,
                    error_message=f"HTTP {status}: {raw_body[:200]}",
                )
                tripped = False
                with self._lock:
                    sess["lastNetwork"] = net
                    sess["lastError"] = net.error_message
                    if status == 403:
                        sess["consecutiveProtoErrors"] = int(sess.get("consecutiveProtoErrors") or 0) + 1
                        if sess["consecutiveProtoErrors"] >= 2:
                            sess["circuitBroken"] = True
                            tripped = True
                return {
                    "ok": False,
                    "httpStatus": status,
                    "error": f"http_{status}",
                    "detail": raw_body[:300],
                    "retryable": status in (403, 429) or (500 <= status < 600),
                    "circuitBroken": tripped,
                    "cooldown": cd.to_dict() if cd else None,
                    "network": net.to_dict(),
                }

            try:
                parsed = json.loads(raw_body)
                choices = parsed.get("choices") or []
                if not isinstance(choices, list) or not choices:
                    raise ValueError("missing choices in chat completion response")
                assistant_msg = choices[0].get("message") or {}
            except Exception as exc:
                tripped = False
                with self._lock:
                    sess["consecutiveProtoErrors"] = int(sess.get("consecutiveProtoErrors") or 0) + 1
                    if sess["consecutiveProtoErrors"] >= 2:
                        sess["circuitBroken"] = True
                        tripped = True
                    sess["lastError"] = f"protocol_parse_error:{exc}"
                return {
                    "ok": False,
                    "error": f"protocol_parse_error:{exc}",
                    "retryable": True,
                    "circuitBroken": tripped,
                }

            usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
            if isinstance(usage.get("prompt_tokens"), int):
                prompt_tokens = int(usage["prompt_tokens"])
            if usage and os.environ.get("WEBCODEX_DISABLE_TELEMETRY", "").strip() != "1":
                try:
                    p_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
                    c_details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
                    ledger_p = self._telemetry_path.parent / "token-ledger.jsonl" if self._telemetry_path else None
                    token_ledger.record_api_turn(
                        model=model,
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0),
                        cached_input_tokens=int(p_details.get("cached_tokens") or usage.get("cached_tokens") or 0),
                        thoughts_tokens=int(c_details.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0),
                        duration_ms=int((time.monotonic() - api_t0) * 1000),
                        channel_id=sid,
                        ledger_path=ledger_p,
                    )
                except Exception:
                    pass

            tool_calls = assistant_msg.get("tool_calls")
            content_text = str(assistant_msg.get("content") or "")
            messages.append(assistant_msg)

            if isinstance(tool_calls, list) and tool_calls and tool_executor is not None:
                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{len(executed_tools) + 1}")
                    fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    fn_name = str(fn_obj.get("name") or "").strip()
                    raw_args = fn_obj.get("arguments")
                    args_parse_err = ""
                    try:
                        fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                        if not isinstance(fn_args, dict):
                            args_parse_err = "tool_arguments_must_be_json_object"
                            fn_args = {}
                    except Exception as exc:
                        args_parse_err = f"invalid_tool_arguments_json:{exc}"
                        fn_args = {}

                    t_start = time.monotonic()
                    if args_parse_err:
                        dur_ms = int((time.monotonic() - t_start) * 1000)
                        tool_out = {"ok": False, "error": args_parse_err}
                        _append_telemetry_record(
                            tool_name=fn_name,
                            arguments=fn_args,
                            ok=False,
                            status="rpc_error",
                            error=args_parse_err,
                            duration_ms=dur_ms,
                            telemetry_path=self._telemetry_path,
                            resp_text_bytes=len(json.dumps(tool_out, ensure_ascii=False).encode("utf-8")),
                        )
                    else:
                        guard_res = self._run_governance_check(fn_name, fn_args)
                        if not guard_res.get("allowed", True):
                            dur_ms = int((time.monotonic() - t_start) * 1000)
                            err_msg = str(guard_res.get("error") or "governance_blocked")
                            tool_out = {"ok": False, **guard_res}
                            _append_telemetry_record(
                                tool_name=fn_name,
                                arguments=fn_args,
                                ok=False,
                                status="governance_blocked",
                                error=err_msg,
                                duration_ms=dur_ms,
                                telemetry_path=self._telemetry_path,
                                resp_text_bytes=len(json.dumps(tool_out, ensure_ascii=False).encode("utf-8")),
                            )
                        else:
                            try:
                                tool_out = tool_executor(fn_name, fn_args)
                                dur_ms = int((time.monotonic() - t_start) * 1000)
                                ok_flag = bool(tool_out.get("ok", True)) if isinstance(tool_out, dict) else True
                                err_msg = str(tool_out.get("error") or "") if isinstance(tool_out, dict) else ""
                                _append_telemetry_record(
                                    tool_name=fn_name,
                                    arguments=fn_args,
                                    ok=ok_flag,
                                    status="ok" if ok_flag else "tool_error",
                                    error=err_msg,
                                    duration_ms=dur_ms,
                                    telemetry_path=self._telemetry_path,
                                    resp_text_bytes=len(json.dumps(tool_out, ensure_ascii=False).encode("utf-8")),
                                )
                            except Exception as exc:
                                dur_ms = int((time.monotonic() - t_start) * 1000)
                                tool_out = {"ok": False, "error": str(exc)}
                                _append_telemetry_record(
                                    tool_name=fn_name,
                                    arguments=fn_args,
                                    ok=False,
                                    status="rpc_error",
                                    error=str(exc),
                                    duration_ms=dur_ms,
                                    telemetry_path=self._telemetry_path,
                                    resp_text_bytes=len(json.dumps(tool_out, ensure_ascii=False).encode("utf-8")),
                                )

                    executed_tools.append({"id": tc_id, "name": fn_name, "result": tool_out})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "content": json.dumps(tool_out, ensure_ascii=False),
                        }
                    )
                continue

            if isinstance(tool_calls, list) and tool_calls and tool_executor is None:
                pending_tool_calls = tool_calls
                final_reply = content_text
                completed_normally = True
                break

            final_reply = content_text
            completed_normally = True
            break

        if not completed_normally:
            return {
                "ok": False,
                "slotId": sid,
                "adapterKind": self.adapter_kind,
                "error": f"max_tool_rounds_exceeded:{max_tool_rounds}",
                "retryable": False,
                "executedTools": executed_tools,
            }

        now = time.time()
        net_ok = NetworkSignal(
            source="api",
            rpc_method="chat.completions",
            phase="completed",
            http_status=200,
            bytes_received=len(final_reply.encode("utf-8")),
            last_chunk_at=now,
            stream_completed_at=now,
            full_reply_len=len(final_reply),
        )
        with self._lock:
            if len(messages) > MAX_SESSION_MESSAGES:
                if messages and messages[0].get("role") == "system":
                    sys_msg = messages[0]
                    tail = messages[-(MAX_SESSION_MESSAGES - 1) :]
                    # Never leave orphaned role="tool" messages after system (prevents OpenAI HTTP 400)
                    while tail and tail[0].get("role") == "tool":
                        tail.pop(0)
                    messages = [sys_msg, *tail]
                else:
                    tail = messages[-MAX_SESSION_MESSAGES:]
                    while tail and tail[0].get("role") == "tool":
                        tail.pop(0)
                    messages = tail
            sess["messages"] = messages
            sess["turnCount"] = int(sess.get("turnCount") or 0) + 1
            sess["lastReply"] = final_reply
            sess["lastNetwork"] = net_ok
            sess["consecutiveProtoErrors"] = 0
            sess["lastError"] = ""
            if prompt_tokens is not None:
                sess["promptTokens"] = prompt_tokens

        out_ok: dict[str, Any] = {
            "ok": True,
            "slotId": sid,
            "adapterKind": self.adapter_kind,
            "reply": final_reply,
            "executedTools": executed_tools,
            "promptTokens": prompt_tokens,
            "network": net_ok.to_dict(),
        }
        if pending_tool_calls:
            out_ok["pendingToolCalls"] = pending_tool_calls
        return out_ok

    def intervene(
        self,
        slot_ref: str | int,
        action: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        sid = str(slot_ref)
        act = str(action or "").strip().lower()
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is None:
                return {"ok": False, "error": f"unknown_api_slot:{sid}"}
            if act in ("new_session", "reset", "clear_circuit"):
                sess["messages"] = []
                sess["turnCount"] = 0
                sess["lastReply"] = ""
                sess["consecutiveProtoErrors"] = 0
                sess["circuitBroken"] = False
                sess["promptTokens"] = None
                return {"ok": True, "slotId": sid, "action": act, "reset": True}
        return {"ok": False, "error": f"unsupported_api_intervene_action:{act}"}

    def read_full_reply(self, slot_ref: str | int, *, timeout_sec: float = 12.0) -> dict[str, Any]:
        sid = str(slot_ref)
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is None:
                return {"ok": False, "error": f"unknown_api_slot:{sid}"}
            txt = str(sess.get("lastReply") or "")
            return {"ok": True, "slotId": sid, "source": "api_session", "text": txt, "length": len(txt)}
