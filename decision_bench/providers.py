"""Pluggable execution backends for decision-point replay.

Supports:
- `dry-run`: zero-API inspection of the exact payload
- `openai`: Direct OpenAI Responses API (native multi-turn tool-call replay)
- `anthropic`: Direct Anthropic Messages API (native multi-turn tool_use replay)
- `claude`: local `claude -p` CLI with `--system-prompt-file` + `--json-schema`
- `codex`: local `codex exec` CLI with `model_instructions_file` + `--output-schema`
- `agy`: local `agy -p` CLI with isolated `.agents/agents/dominion.md`
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ir import DecisionCase
from .transforms import render_transcript_prompt


@dataclass
class BackendRequest:
    case: DecisionCase
    mode: str  # "exact" | "clean"
    tool_name: str
    tool_description: str
    output_schema: dict[str, Any]
    replay_instruction: str
    clean_prompt: str | None = None
    model: str | None = None
    effort: str | None = None
    timeout_s: int = 180
    include_thinking_in_transcript: bool = True
    auth_dir: str | None = None


@dataclass
class BackendResponse:
    parsed: dict[str, Any] | None = None
    raw_text: str = ""
    thinking: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0
    error: str | None = None


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort extraction of a JSON object from raw model text."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        val = json.loads(stripped)
        if isinstance(val, dict):
            return val
    except json.JSONDecodeError:
        pass

    # Look for fenced ```json ... ``` blocks (prefer the last one)
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL | re.IGNORECASE)
    for block in reversed(fenced):
        try:
            val = json.loads(block)
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            continue

    # Fall back to balanced-brace scan from the end
    decoder = json.JSONDecoder()
    starts = [i for i, ch in enumerate(stripped) if ch == "{"]
    for pos in reversed(starts):
        try:
            val, _ = decoder.raw_decode(stripped[pos:])
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            continue
    return None


def _prompt_for_single_shot(req: BackendRequest) -> str:
    if req.mode == "clean":
        if not req.clean_prompt:
            raise ValueError("clean mode requires clean_prompt")
        return req.clean_prompt
    text = render_transcript_prompt(
        req.case,
        req.replay_instruction,
        include_thinking=req.include_thinking_in_transcript,
    )
    return _system_for_single_shot(text)


def _system_for_single_shot(system: str) -> str:
    """Adjust live-play tool-only prohibitions so single-shot JSON replay works cleanly."""
    text = system.replace(
        "Never print a JSON action in place of calling a tool.",
        "In this offline single-decision replay, output the chosen action as a single JSON object matching the required schema.",
    )
    return text


class DryRunBackend:
    name = "dry-run"

    def run(self, req: BackendRequest) -> BackendResponse:
        prompt = _prompt_for_single_shot(req)
        sys_len = len(req.case.system)
        prompt_len = len(prompt)
        info = {
            "mode": req.mode,
            "system_chars": sys_len,
            "prompt_chars": prompt_len,
            "approx_tokens": (sys_len + prompt_len) // 4,
            "prefix_messages": len(req.case.messages),
        }
        return BackendResponse(
            parsed=None,
            raw_text=json.dumps(info, indent=2),
            usage={"approx_input_tokens": info["approx_tokens"]},
            duration_s=0.0,
            error="dry-run",
        )


class OpenAIResponsesBackend:
    """Direct OpenAI Responses API with native multi-turn tool-call replay."""

    name = "openai"

    def run(self, req: BackendRequest) -> BackendResponse:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            return BackendResponse(error="OPENAI_API_KEY is not set")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = req.model or "gpt-5"

        if req.mode == "clean":
            items: list[dict[str, Any]] = [
                {"type": "message", "role": "user", "content": req.clean_prompt or ""}
            ]
        else:
            items = []
            for msg in req.case.messages:
                if msg.role == "user":
                    if msg.content:
                        items.append({"type": "message", "role": "user", "content": msg.content})
                    for tr in msg.tool_results:
                        items.append(
                            {
                                "type": "function_call_output",
                                "call_id": tr.call_id,
                                "output": tr.content,
                            }
                        )
                elif msg.role == "assistant":
                    if msg.content:
                        items.append(
                            {"type": "message", "role": "assistant", "content": msg.content}
                        )
                    for tc in msg.tool_calls:
                        items.append(
                            {
                                "type": "function_call",
                                "call_id": tc.id,
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            }
                        )
                elif msg.role == "tool":
                    for tr in msg.tool_results:
                        items.append(
                            {
                                "type": "function_call_output",
                                "call_id": tr.call_id,
                                "output": tr.content,
                            }
                        )

        body: dict[str, Any] = {
            "model": model,
            "instructions": req.case.system,
            "input": items,
            "tools": [
                {
                    "type": "function",
                    "name": req.tool_name,
                    "description": req.tool_description,
                    "parameters": req.output_schema,
                }
            ],
            "tool_choice": {"type": "function", "name": req.tool_name},
            "parallel_tool_calls": False,
        }
        if req.effort:
            body["reasoning"] = {"effort": req.effort, "summary": "detailed"}

        t0 = time.monotonic()
        request = urllib.request.Request(
            f"{base_url}/responses",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=req.timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:500]
            return BackendResponse(
                duration_s=time.monotonic() - t0,
                error=f"OpenAI HTTP {e.code}: {err_body}",
            )
        except Exception as e:
            return BackendResponse(duration_s=time.monotonic() - t0, error=str(e))

        duration = time.monotonic() - t0
        parsed: dict[str, Any] | None = None
        thinking_parts: list[str] = []
        text_parts: list[str] = []
        for item in data.get("output", []):
            itype = item.get("type")
            if itype == "function_call" and parsed is None:
                raw_args = item.get("arguments", "")
                if isinstance(raw_args, str):
                    parsed = extract_json_object(raw_args)
                elif isinstance(raw_args, dict):
                    parsed = raw_args
                text_parts.append(str(raw_args))
            elif itype == "reasoning":
                for s in item.get("summary") or []:
                    if isinstance(s, dict) and s.get("text"):
                        thinking_parts.append(s["text"])
            elif itype == "message":
                for c in item.get("content") or []:
                    if isinstance(c, dict) and c.get("text"):
                        text_parts.append(c["text"])

        raw_text = "\n".join(text_parts)
        if parsed is None:
            parsed = extract_json_object(raw_text)
        return BackendResponse(
            parsed=parsed,
            raw_text=raw_text,
            thinking="\n".join(thinking_parts) or None,
            usage=dict(data.get("usage") or {}),
            duration_s=duration,
            error=None if parsed is not None else "no tool call or JSON object in response",
        )


class AnthropicMessagesBackend:
    """Direct Anthropic Messages API with native multi-turn tool_use replay."""

    name = "anthropic"

    def run(self, req: BackendRequest) -> BackendResponse:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return BackendResponse(error="ANTHROPIC_API_KEY is not set")
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
        model = req.model or "claude-opus-4-6"

        if req.mode == "clean":
            messages: list[dict[str, Any]] = [
                {"role": "user", "content": req.clean_prompt or ""}
            ]
        else:
            messages = []

            def append_msg(role: str, blocks: list[dict[str, Any]]) -> None:
                if not blocks:
                    return
                if messages and messages[-1]["role"] == role:
                    messages[-1]["content"].extend(blocks)
                else:
                    messages.append({"role": role, "content": list(blocks)})

            for msg in req.case.messages:
                if msg.role == "user":
                    blocks: list[dict[str, Any]] = []
                    if msg.content:
                        blocks.append({"type": "text", "text": msg.content})
                    for tr in msg.tool_results:
                        blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tr.call_id,
                                "content": tr.content,
                                "is_error": not tr.ok,
                            }
                        )
                    append_msg("user", blocks)
                elif msg.role == "tool":
                    blocks = [
                        {
                            "type": "tool_result",
                            "tool_use_id": tr.call_id,
                            "content": tr.content,
                            "is_error": not tr.ok,
                        }
                        for tr in msg.tool_results
                    ]
                    append_msg("user", blocks)
                elif msg.role == "assistant":
                    blocks = []
                    if msg.content:
                        blocks.append({"type": "text", "text": msg.content})
                    for tc in msg.tool_calls:
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc.id,
                                "name": tc.name,
                                "input": tc.arguments,
                            }
                        )
                    append_msg("assistant", blocks)

        body: dict[str, Any] = {
            "model": model,
            "max_tokens": 4096,
            "system": req.case.system,
            "messages": messages,
            "tools": [
                {
                    "name": req.tool_name,
                    "description": req.tool_description,
                    "input_schema": req.output_schema,
                }
            ],
            "tool_choice": {"type": "tool", "name": req.tool_name},
        }

        t0 = time.monotonic()
        request = urllib.request.Request(
            f"{base_url}/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=req.timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:500]
            return BackendResponse(
                duration_s=time.monotonic() - t0,
                error=f"Anthropic HTTP {e.code}: {err_body}",
            )
        except Exception as e:
            return BackendResponse(duration_s=time.monotonic() - t0, error=str(e))

        duration = time.monotonic() - t0
        parsed: dict[str, Any] | None = None
        thinking_parts: list[str] = []
        text_parts: list[str] = []
        for block in data.get("content", []):
            btype = block.get("type")
            if btype == "tool_use" and parsed is None:
                inp = block.get("input")
                if isinstance(inp, dict):
                    parsed = inp
                text_parts.append(json.dumps(inp, ensure_ascii=False))
            elif btype == "thinking" and block.get("thinking"):
                thinking_parts.append(block["thinking"])
            elif btype == "text" and block.get("text"):
                text_parts.append(block["text"])

        raw_text = "\n".join(text_parts)
        if parsed is None:
            parsed = extract_json_object(raw_text)
        return BackendResponse(
            parsed=parsed,
            raw_text=raw_text,
            thinking="\n".join(thinking_parts) or None,
            usage=dict(data.get("usage") or {}),
            duration_s=duration,
            error=None if parsed is not None else "no tool_use or JSON object in response",
        )


class ClaudeCLIBackend:
    """Runs local `claude -p` CLI with exact system prompt and JSON schema."""

    name = "claude"

    def run(self, req: BackendRequest) -> BackendResponse:
        prompt = _prompt_for_single_shot(req)
        system = _system_for_single_shot(req.case.system)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="dbench-claude-") as tmp:
            work = Path(tmp)
            sys_file = work / "system.txt"
            sys_file.write_text(system, encoding="utf-8")
            cmd = [
                "claude",
                "-p",
                "--restricted",
                "--setting-sources",
                "",
                "--tools",
                "",
                "--no-chrome",
                "--no-session-persistence",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--permission-prompts",
                "none",
                "--output-format",
                "json",
                "--system-prompt-file",
                str(sys_file),
                "--json-schema",
                json.dumps(req.output_schema),
            ]
            if req.model:
                cmd.extend(["--model", req.model])
            if req.effort:
                cmd.extend(["--effort", req.effort])
            env = dict(os.environ)
            env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
            env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=str(work),
                    env=env,
                    timeout=req.timeout_s,
                    check=False,
                )
            except Exception as e:
                return BackendResponse(duration_s=time.monotonic() - t0, error=str(e))

        duration = time.monotonic() - t0
        if proc.returncode != 0:
            return BackendResponse(
                raw_text=proc.stdout,
                duration_s=duration,
                error=f"claude exited {proc.returncode}: {proc.stderr.strip()[:400]}",
            )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = extract_json_object(proc.stdout)
            return BackendResponse(
                parsed=parsed,
                raw_text=proc.stdout,
                duration_s=duration,
                error=None if parsed else "invalid JSON from claude",
            )
        if payload.get("is_error"):
            return BackendResponse(
                raw_text=proc.stdout,
                duration_s=duration,
                error=str(payload.get("result") or "claude error"),
            )
        structured = payload.get("structured_output")
        if isinstance(structured, dict):
            parsed = structured
            raw_text = json.dumps(structured, ensure_ascii=False)
        else:
            raw_text = str(payload.get("result") or "")
            parsed = extract_json_object(raw_text)
        return BackendResponse(
            parsed=parsed,
            raw_text=raw_text,
            usage=dict(payload.get("usage") or {}),
            duration_s=duration,
            error=None if parsed else "no JSON decision in claude response",
        )


class CodexCLIBackend:
    """Runs local `codex exec` CLI with exact instructions file and output schema."""

    name = "codex"

    def run(self, req: BackendRequest) -> BackendResponse:
        prompt = _prompt_for_single_shot(req)
        system = _system_for_single_shot(req.case.system)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="dbench-codex-") as tmp:
            work = Path(tmp)
            sys_file = work / "instructions.txt"
            sys_file.write_text(system, encoding="utf-8")
            schema_file = work / "schema.json"
            schema_file.write_text(json.dumps(req.output_schema), encoding="utf-8")
            cmd = [
                "codex",
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--sandbox",
                "read-only",
                "--json",
                "--disable",
                "shell_tool",
                "-c",
                'approval_policy="never"',
                "-c",
                "agents.enabled=false",
                "-c",
                'web_search="disabled"',
                "-c",
                f'model_instructions_file="{sys_file}"',
                "-c",
                'model_reasoning_summary="detailed"',
                "--output-schema",
                str(schema_file),
            ]
            if req.model:
                cmd.extend(["--model", req.model])
            if req.effort:
                cmd.extend(["-c", f'model_reasoning_effort="{req.effort}"'])
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=str(work),
                    timeout=req.timeout_s,
                    check=False,
                )
            except Exception as e:
                return BackendResponse(duration_s=time.monotonic() - t0, error=str(e))

        duration = time.monotonic() - t0
        if proc.returncode != 0:
            return BackendResponse(
                raw_text=proc.stdout,
                duration_s=duration,
                error=f"codex exited {proc.returncode}: {proc.stderr.strip()[:400]}",
            )
        messages: list[str] = []
        thinking: list[str] = []
        usage: dict[str, Any] = {}
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    messages.append(item["text"])
                elif item.get("type") == "reasoning" and item.get("text"):
                    thinking.append(item["text"])
            elif ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]

        raw_text = "\n".join(messages)
        parsed = extract_json_object(raw_text)
        return BackendResponse(
            parsed=parsed,
            raw_text=raw_text,
            thinking="\n".join(thinking) or None,
            usage=usage,
            duration_s=duration,
            error=None if parsed else "no JSON decision in codex response",
        )


class AgyCLIBackend:
    """Runs local `agy -p` CLI with an isolated dominion agent & patched system prompt."""

    name = "agy"

    def run(self, req: BackendRequest) -> BackendResponse:
        prompt = _prompt_for_single_shot(req)
        system = _system_for_single_shot(req.case.system)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="dbench-agy-") as tmp:
            work = Path(tmp)
            agent_dir = work / ".agents" / "agents"
            agent_dir.mkdir(parents=True, exist_ok=True)
            agent_md = (
                "---\n"
                "name: dominion-bench\n"
                "description: Offline single-decision benchmark replay\n"
                "tools: [finish]\n"
                "mainAgent: true\n"
                "subagent: false\n"
                "commandExecutionPolicy: off\n"
                "mcpServers: []\n"
                "skills: []\n"
                "plugins: []\n"
                "---\n"
                f"{system}\n"
            )
            (agent_dir / "dominion-bench.md").write_text(agent_md, encoding="utf-8")
            settings_file = work / "settings.json"
            settings_file.write_text(
                json.dumps(
                    {
                        "permissions": {
                            "deny": [
                                "write_file(*)",
                                "read_url(*)",
                                "execute_url(*)",
                                "read_file(*)",
                                "command(*)",
                                "mcp(*)",
                            ],
                            "ask": [],
                            "allow": [],
                        },
                        "toolPermission": "request-review",
                    }
                ),
                encoding="utf-8",
            )
            schema_file = work / "schema.json"
            schema_file.write_text(json.dumps(req.output_schema), encoding="utf-8")
            cmd = [
                "agy",
                "-p",
                "",
                "--settings",
                str(settings_file),
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--disable-slash-commands",
                "--json-schema",
                str(schema_file),
                "--agent",
                "dominion-bench",
            ]
            if req.model:
                cmd.extend(["--model", req.model])
            if req.effort:
                cmd.extend(["--effort", req.effort])
            env = dict(os.environ)
            auth_dir = req.auth_dir or os.environ.get("DOMINION_AGY_AUTH_DIR")
            default_auth = Path.home() / ".local/state/dominion/antigravity-auth"
            if not auth_dir and default_auth.exists():
                auth_dir = str(default_auth)
            if auth_dir:
                fake_home = work / "home"
                gemini_dir = fake_home / ".gemini"
                cli_dir = gemini_dir / "antigravity-cli"
                cli_dir.mkdir(parents=True, exist_ok=True)
                auth_path = Path(auth_dir)
                for rel in (
                    "antigravity-cli/antigravity-oauth-token",
                    "antigravity-cli/installation_id",
                ):
                    src = auth_path / rel
                    if src.exists():
                        os.symlink(src, gemini_dir / rel)
                env["HOME"] = str(fake_home)
                env["GEMINI_HOME"] = str(gemini_dir)
                env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
                env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            stdin_payload = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            try:
                proc = subprocess.run(
                    cmd,
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                    cwd=str(work),
                    env=env,
                    timeout=req.timeout_s,
                    check=False,
                )
            except Exception as e:
                return BackendResponse(duration_s=time.monotonic() - t0, error=str(e))

        duration = time.monotonic() - t0
        result_text = ""
        usage: dict[str, Any] = {}
        thinking_parts: list[str] = []
        status_err: str | None = None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_thought" and su.get("text_delta"):
                    thinking_parts.append(su["text_delta"])
                if isinstance(su.get("usage"), dict):
                    usage = su["usage"]
            elif ev.get("event") == "result":
                res = ev.get("result") or {}
                if res.get("status") != "SUCCESS":
                    status_err = f"agy status={res.get('status')}: {res}"
                elif isinstance(res.get("response"), str):
                    result_text = res["response"]

        if proc.returncode != 0 and not result_text:
            return BackendResponse(
                raw_text=proc.stdout,
                duration_s=duration,
                error=f"agy exited {proc.returncode}: {proc.stderr.strip()[:400]}",
            )
        if status_err:
            return BackendResponse(raw_text=result_text, duration_s=duration, error=status_err)

        parsed = extract_json_object(result_text)
        return BackendResponse(
            parsed=parsed,
            raw_text=result_text,
            thinking="".join(thinking_parts) or None,
            usage=usage,
            duration_s=duration,
            error=None if parsed else "no JSON decision in agy response",
        )


BACKENDS: dict[str, Any] = {
    "dry-run": DryRunBackend,
    "openai": OpenAIResponsesBackend,
    "anthropic": AnthropicMessagesBackend,
    "claude": ClaudeCLIBackend,
    "codex": CodexCLIBackend,
    "agy": AgyCLIBackend,
}


def get_backend(name: str):
    cls = BACKENDS.get(name)
    if cls is None:
        raise ValueError(f"unknown backend {name!r}; expected one of {sorted(BACKENDS)}")
    return cls()
