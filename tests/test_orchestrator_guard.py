# -*- coding: utf-8 -*-
"""Automated behavioral tests for orchestrator_guard.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).resolve().parent.parent / "hooks" / "orchestrator_guard.py"
PY = sys.executable


def invoke(payload: dict) -> dict:
    proc = subprocess.run(
        [PY, str(GUARD)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=5,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        art_a = str(Path(tmp) / "conv-a")
        art_b = str(Path(tmp) / "conv-b")

        # 1. Normal conversation stays untouched (PreToolUse/Stop MUST return {"decision": "allow"})
        assert invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 1, "lastUserInput": "帮我改一下 bug"}) == {}
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/app.py"}}}) == {"decision": "allow"}

        # 2. Activate in Conversation A
        r_on = invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 2, "lastUserInput": "开启网页编排模式，帮我把整个认证模块派给 AI Studio Build 做"})
        msg_on = r_on["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "纯编排监工模式" in msg_on and "已开启" not in msg_on or "开启【网页纯编排监工模式】" in msg_on

        # 3. Conversation B remains completely unaffected
        assert invoke({"hookEventName": "PreInvocation", "conversationId": "b", "artifactDirectoryPath": art_b, "invocationNum": 0, "initialNumSteps": 1, "lastUserInput": "写个脚本"}) == {}
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "b", "artifactDirectoryPath": art_b, "toolCall": {"name": "write_file", "args": {"Path": "D:/proj/src/app.py"}}}) == {"decision": "allow"}

        # 4. PreToolUse physically denies source code edits in Conversation A
        r_deny = invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/auth.py"}}})
        assert r_deny.get("decision") == "deny" and "auth.py" in r_deny.get("reason", "")

        # 5. PreToolUse allows PLAN.md, HANDOFF.md, docs/*.md, and artifacts
        for allowed in (
            f"{art_a}/implementation_plan.md",
            "D:/proj/PLAN.md",
            "D:/proj/HANDOFF_v2.md",
            "D:/proj/docs/architecture.md",
        ):
            r_ok = invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "write_file", "args": {"Path": allowed}}})
            assert r_ok.get("decision") == "allow", f"Expected allow for {allowed}, got {r_ok}"

        # 6. PreToolUse on run_command allows read/test, blocks shell source writes
        r_test = invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff && pytest -q"}}})
        assert r_test.get("decision") == "allow"
        r_sh_deny = invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "run_command", "args": {"CommandLine": "Set-Content -Path src/auth.py -Value 'x'"}}})
        assert r_sh_deny.get("decision") == "deny"

        # 7. Stop catches give-up after denied edit once, never loops on continuationActive=True
        r_stop = invoke({"hookEventName": "Stop", "conversationId": "a", "artifactDirectoryPath": art_a, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        assert r_stop.get("decision") == "continue"
        r_stop2 = invoke({"hookEventName": "Stop", "conversationId": "a", "artifactDirectoryPath": art_a, "terminationReason": "NO_TOOL_CALL", "continuationActive": True})
        assert r_stop2 == {"decision": "allow"}

        # 8. PostToolUse records bound tabId (including lazy call_mcp_tool), and compaction triggers re-anchor with tabId!
        invoke({
            "hookEventName": "PostToolUse",
            "conversationId": "a",
            "artifactDirectoryPath": art_a,
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "web-supervisor",
                    "ToolName": "web_dispatch_task",
                    "Arguments": {"tab_id": 100001, "profile": "aistudio_autonomous"},
                },
            },
        })
        # Observe high step count, then simulate /compact dropping initialNumSteps from 40 -> 4
        invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 1, "initialNumSteps": 40, "lastUserInput": ""})
        r_compact = invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 2, "initialNumSteps": 4, "lastUserInput": ""})
        msg_compact = r_compact["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "上下文已压缩" in msg_compact and "tab_id=100001" in msg_compact

        # 9. One-turn bypass & permanent deactivate
        invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 6, "lastUserInput": "临时放行本地修改这 1 行"})
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/auth.py"}}}) == {"decision": "allow"}
        # Next user turn automatically re-locks
        invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 8, "lastUserInput": "继续推进下一步"})
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/auth.py"}}}).get("decision") == "deny"
        # Deactivate
        r_off = invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 10, "lastUserInput": "关闭网页编排模式"})
        assert "已关闭" in r_off["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/auth.py"}}}) == {"decision": "allow"}

        # 10. MCP code-write tools via call_mcp_tool (e.g. serena-lsp) MUST be denied while locked
        invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 12, "lastUserInput": "开启网页编排模式"})
        r_mcp_deny = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "serena_serena-lsp", "ToolName": "replace_content", "Arguments": {"relative_path": "src/auth.py"}}},
        })
        assert r_mcp_deny.get("decision") == "deny"

        # 11. Path traversal docs/../../README.md MUST be denied
        r_trav = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "write_file", "args": {"Path": "D:/proj/docs/../../README.md"}},
        })
        assert r_trav.get("decision") == "deny"

        # 12. Shell art_dir substring bypass MUST be denied; read-only rg "write_text(" & Set-Content PLAN.md MUST be allowed
        r_bypass = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "run_command", "args": {"CommandLine": f"Set-Content src/auth.py 'hack' # {art_a}"}},
        })
        assert r_bypass.get("decision") == "deny"
        r_rg = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'rg "write_text(" src/'}},
        })
        assert r_rg.get("decision") == "allow"
        r_plan_sc = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "Set-Content -Path PLAN_WAVE_1.md -Value 'ok'"}},
        })
        assert r_plan_sc.get("decision") == "allow"

        # 13. Negated phrase "不要关闭网页编排模式" MUST NOT deactivate lock
        invoke({"hookEventName": "PreInvocation", "conversationId": "a", "artifactDirectoryPath": art_a, "invocationNum": 0, "initialNumSteps": 14, "lastUserInput": "注意不要关闭网页编排模式，继续监督"})
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/auth.py"}}}).get("decision") == "deny"

        # 14. Chained command after read-only prefix MUST be denied
        r_chain = invoke({
            "hookEventName": "PreToolUse", "conversationId": "a", "artifactDirectoryPath": art_a,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status && python -c \"open('src/auth.py','w').write('x')\""}},
        })
        assert r_chain.get("decision") == "deny"

        # 15. Casual mid-sentence mention MUST NOT falsely lock a normal conversation
        art_c = str(Path(tmp) / "conv-c")
        r_casual = invoke({
            "hookEventName": "PreInvocation", "conversationId": "c", "artifactDirectoryPath": art_c,
            "invocationNum": 0, "initialNumSteps": 2,
            "lastUserInput": "我觉得可以加一个斜杠命令，里面写这个提示词，就是开启网页编排模式。",
        })
        assert r_casual == {}, f"Mid-sentence mention must not lock, got {r_casual}"
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "c", "artifactDirectoryPath": art_c, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/app.py"}}}) == {"decision": "allow"}

        # 16. /web-orch handoff in old chat MUST NOT lock; line-start /goal /web-orch MUST lock
        r_ho = invoke({
            "hookEventName": "PreInvocation", "conversationId": "c", "artifactDirectoryPath": art_c,
            "invocationNum": 0, "initialNumSteps": 4,
            "lastUserInput": "/web-orch 写个 handoff 给新对话",
        })
        assert r_ho == {}, f"Old-chat handoff invocation must not lock, got {r_ho}"
        r_slash_on = invoke({
            "hookEventName": "PreInvocation", "conversationId": "c", "artifactDirectoryPath": art_c,
            "invocationNum": 0, "initialNumSteps": 6,
            "lastUserInput": "/goal /web-orch\n按 HANDOFF.md 继续推进",
        })
        assert "已为当前对话开启" in r_slash_on["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert invoke({"hookEventName": "PreToolUse", "conversationId": "c", "artifactDirectoryPath": art_c, "toolCall": {"name": "edit_file", "args": {"Path": "D:/proj/src/app.py"}}}).get("decision") == "deny"

        # 17. PowerShell $() subexpression inside Set-Content PLAN.md MUST be denied (P1-9)
        r_subexpr = invoke({
            "hookEventName": "PreToolUse", "conversationId": "c", "artifactDirectoryPath": art_c,
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'Set-Content PLAN.md "$(Set-Content src/a.py x)"'}},
        })
        assert r_subexpr.get("decision") == "deny", f"Subexpression bypass must be denied, got {r_subexpr}"

        # 18. WebCodex patch_file & edit_project_files via call_mcp_tool MUST be denied in orchestrator mode (H3c)
        r_patch = invoke({
            "hookEventName": "PreToolUse", "conversationId": "c", "artifactDirectoryPath": art_c,
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "webcodex", "ToolName": "patch_file", "Arguments": {"project": "~p1", "path": "src/app.py"}}},
        })
        assert r_patch.get("decision") == "deny", f"patch_file must be denied in orchestrator mode, got {r_patch}"
        r_epf = invoke({
            "hookEventName": "PreToolUse", "conversationId": "c", "artifactDirectoryPath": art_c,
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "webcodex", "ToolName": "edit_project_files", "Arguments": {"project": "~p1", "changes": [{"path": "src/app.py"}]}}},
        })
        assert r_epf.get("decision") == "deny", f"edit_project_files must be denied in orchestrator mode, got {r_epf}"

        # 19. Windows CP936 / PYTHONUTF8=0 raw UTF-8 stdin bytes resilience
        env_cp = dict(**__import__("os").environ, PYTHONUTF8="0")
        art_cp = str(Path(tmp) / "conv-cp936")
        raw_in = json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "cp",
            "artifactDirectoryPath": art_cp,
            "invocationNum": 0,
            "initialNumSteps": 2,
            "lastUserInput": "开启网页编排模式，派给 AI Studio Build",
        }, ensure_ascii=False).encode("utf-8")
        p_cp = subprocess.run([PY, str(GUARD)], input=raw_in, capture_output=True, env=env_cp, check=True, timeout=5)
        out_cp = json.loads(p_cp.stdout.decode("utf-8"))
        assert "injectSteps" in out_cp, f"Expected injectSteps under PYTHONUTF8=0, got {out_cp}"

    print("ALL ORCHESTRATOR GUARD TESTS PASSED (19/19)!")


def test_orchestrator_guard_suite():
    main()


if __name__ == "__main__":
    main()
