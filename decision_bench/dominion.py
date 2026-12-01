"""Dominion adapter for `decision_bench`.

Extracts decision-point cases from `dominion-server` `interactions.jsonl`
archives across all five runner formats (`antigravity`, `openai`, `anthropic`,
`claude`, `codex`), patches `dominion-playbook` files at any git revision,
renders history-free clean-state prompts from `agent-view@2`, and normalizes
and validates chosen moves against the decision's legal options.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ir import (
    DecisionCase,
    FileRef,
    Message,
    ObservedAction,
    Rubric,
    RubricEntry,
    ToolCall,
    ToolResult,
)
from .transforms import patch_case_files, strip_matching_lines

PLAYBOOK_REPO = "playbook"
LIVE_DECISIONS_PATH = "skills/play-game/references/live-decisions.md"
LIVE_DECISIONS_HEADING = "# Decisions at the table"
LIVE_DECISIONS_STOP_MARKERS = [
    "Your game tools are named",
    "The game's MCP tools",
]

STEP_TOOL_NAME = "step"
STEP_TOOL_DESCRIPTION = (
    "Answer the open Dominion decision with chosen option indices (or name when "
    "nameAny is true), matching expect labels, and brief reasoning in why."
)
STEP_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "description": "The open decision id."},
        "indices": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Chosen option index(es), ordered top-first when ordered.",
        },
        "expect": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Label or card name for each chosen index, in order.",
        },
        "name": {
            "type": ["string", "null"],
            "description": "Card name when nameAny is true; otherwise omit or null.",
        },
        "why": {
            "type": "string",
            "description": "Concise explanation of why you chose this move.",
        },
    },
    "required": ["decision", "indices", "expect", "name", "why"],
    "additionalProperties": False,
}


@dataclass
class DecisionSummary:
    seq_index: int  # 1-based decision number in this archive
    record_index: int  # line index of the request record in interactions.jsonl
    decision_id: str
    turn: int | None
    phase: str | None
    prompt: str
    tool: str
    chosen: str
    why: str
    options_count: int


def resolve_archive_path(path: Path) -> Path:
    if path.is_dir():
        candidate = path / "interactions.jsonl"
        if candidate.exists():
            return candidate
    if path.is_file():
        return path
    raise FileNotFoundError(f"no interactions.jsonl found at {path}")


def _load_records(archive_path: Path) -> list[dict[str, Any]]:
    path = resolve_archive_path(archive_path)
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            records.append(json.loads(line))
    return records


def _extract_view(reply_json: Any) -> dict[str, Any] | None:
    if not isinstance(reply_json, dict):
        return None
    if isinstance(reply_json.get("view"), dict):
        return reply_json["view"]
    if "game" in reply_json or "decision" in reply_json:
        return reply_json
    return None


def _normalize_tool_name(name: str) -> str:
    for prefix in ("mcp_dominion_", "mcp__dominion__", "dominion:"):
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _clean_arguments(args: Any) -> dict[str, Any]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return {"raw": args}
    if not isinstance(args, dict):
        return {}
    return {k: v for k, v in args.items() if k not in ("token", "authorization", "access_token")}


def _option_label(opt: dict[str, Any]) -> str:
    label = opt.get("label") or opt.get("card") or str(opt.get("index", ""))
    return str(label).strip()


def _canonical_from_request(
    tool: str,
    arguments: dict[str, Any],
    decision: dict[str, Any] | None,
) -> str:
    t = _normalize_tool_name(tool)
    if t == "play_treasures":
        return "Play Treasures"
    if arguments.get("name"):
        return f"Name {arguments['name']}"

    options_by_idx: dict[int, dict[str, Any]] = {}
    if isinstance(decision, dict):
        for opt in decision.get("options") or []:
            if isinstance(opt, dict) and "index" in opt:
                options_by_idx[int(opt["index"])] = opt

    indices = arguments.get("indices")
    if isinstance(indices, list):
        if not indices:
            return "Pass / None"
        labels: list[str] = []
        for idx in indices:
            try:
                i = int(idx)
            except (TypeError, ValueError):
                labels.append(str(idx))
                continue
            if i in options_by_idx:
                labels.append(_option_label(options_by_idx[i]))
            else:
                labels.append(f"#{i}")
        return " + ".join(labels)

    expect = arguments.get("expect")
    if isinstance(expect, list) and expect:
        return " + ".join(str(x) for x in expect)
    return t


def _detect_runner_kind(records: list[dict[str, Any]]) -> str:
    for rec in records[:25]:
        if rec.get("kind") == "direct_instructions":
            return "direct"
        if rec.get("kind") == "native_request":
            prog = str((rec.get("data") or {}).get("program") or "").lower()
            if prog in ("antigravity", "claude", "codex"):
                return prog
        if rec.get("kind") == "seat":
            ag = (rec.get("data") or {}).get("agent") or {}
            prog = str(ag.get("program") or ag.get("provider") or "").lower()
            if prog in ("openai", "anthropic"):
                return "direct"
            if prog in ("antigravity", "claude", "codex"):
                return prog
    return "unknown"


def _find_conversation_start(records: list[dict[str, Any]]) -> int:
    for i, rec in enumerate(records):
        if rec.get("kind") in ("native_request", "direct_instructions"):
            return i
    return 0


def _is_decision_request(rec: dict[str, Any]) -> bool:
    if rec.get("kind") != "request":
        return False
    d = rec.get("data") or {}
    if d.get("source") != "dominion":
        return False
    return _normalize_tool_name(str(d.get("tool") or "")) in ("step", "play_treasures")


def list_decisions(archive_path: Path) -> list[DecisionSummary]:
    """List every decision answer recorded in an `interactions.jsonl` archive."""
    records = _load_records(archive_path)
    latest_view: dict[str, Any] | None = None
    out: list[DecisionSummary] = []
    seq = 0

    for idx, rec in enumerate(records):
        kind = rec.get("kind")
        data = rec.get("data") or {}
        if kind == "response" and data.get("source") == "dominion":
            view = _extract_view((data.get("reply") or {}).get("json"))
            if view is not None:
                latest_view = view
        elif _is_decision_request(rec):
            seq += 1
            tool = _normalize_tool_name(str(data.get("tool") or ""))
            args = _clean_arguments(data.get("arguments"))
            dec = (latest_view or {}).get("decision") if isinstance(latest_view, dict) else None
            dec_id = str(
                args.get("decision")
                or args.get("decision_id")
                or (dec.get("id") if isinstance(dec, dict) else "")
                or f"step-{seq}"
            )
            turn_obj = (latest_view or {}).get("turn") if isinstance(latest_view, dict) else None
            turn_num = turn_obj.get("number") if isinstance(turn_obj, dict) else None
            phase = turn_obj.get("phase") if isinstance(turn_obj, dict) else None
            prompt = str(dec.get("prompt") or "") if isinstance(dec, dict) else ""
            chosen = _canonical_from_request(tool, args, dec)
            why = str(args.get("why") or "")
            opt_cnt = len(dec.get("options") or []) if isinstance(dec, dict) else 0
            out.append(
                DecisionSummary(
                    seq_index=seq,
                    record_index=idx,
                    decision_id=dec_id,
                    turn=turn_num,
                    phase=phase,
                    prompt=prompt,
                    tool=tool,
                    chosen=chosen,
                    why=why,
                    options_count=opt_cnt,
                )
            )
    return out


def _select_decision(
    decisions: list[DecisionSummary],
    selector: str,
) -> DecisionSummary:
    sel = selector.strip()
    if sel.startswith("#") and sel[1:].isdigit():
        num = int(sel[1:])
        for d in decisions:
            if d.seq_index == num:
                return d
        raise ValueError(f"decision {sel} out of range (1..{len(decisions)})")
    if sel.isdigit():
        num = int(sel)
        for d in decisions:
            if d.seq_index == num:
                return d
    for d in decisions:
        if d.decision_id == sel:
            return d
    matches = [d for d in decisions if sel.lower() in d.decision_id.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            f"ambiguous decision selector {selector!r}; matches: "
            + ", ".join(m.decision_id for m in matches[:5])
        )
    raise ValueError(f"no decision matching {selector!r} in archive")


def _extract_card_ratings_table(text: str) -> str | None:
    if "| Card | Rating |" not in text:
        return None
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if "| Card | Rating |" in l), None)
    if start is None:
        return None
    end = start
    while end < len(lines) and lines[end].strip().startswith("|"):
        end += 1
    return "\n".join(lines[start:end])


def _extract_playbook_file_ref(
    tool_name: str,
    arguments: dict[str, Any],
    playbook_digest: str | None = None,
) -> FileRef | None:
    norm = _normalize_tool_name(tool_name).lower()
    if norm not in ("read_file", "read"):
        return None
    # Skip partial line-range reads so patching never replaces a slice with a whole file.
    if any(arguments.get(k) is not None for k in ("start_line", "end_line", "StartLine", "EndLine", "offset", "limit")):
        return None
    path = arguments.get("path") or arguments.get("file_path") or arguments.get("Path")
    if not isinstance(path, str) or not path:
        return None
    rel = path
    for prefix in ("/playbook/", "playbook/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix) :]
    rel = rel.lstrip("/")
    if rel.startswith(("context/", "skills/", "data/", "protocol/")) or rel == "AGENTS.md":
        return FileRef(repo=PLAYBOOK_REPO, path=rel, digest=playbook_digest)
    return None


def _reconstruct_prefix_messages(
    records: list[dict[str, Any]],
    runner_kind: str,
    conv_start: int,
    target_req_idx: int,
    playbook_digest: str | None,
) -> tuple[str, list[Message]]:
    """Reconstruct exact `(system, messages)` strictly before `target_req_idx`."""
    system = ""
    initial_user = ""

    # Pull system prompt & initial user prompt
    for rec in records[: conv_start + 5]:
        k = rec.get("kind")
        d = rec.get("data") or {}
        if k == "direct_instructions" and not system:
            system = str(d.get("instructions") or "")
        elif k == "native_request":
            if d.get("system") and not system:
                system = str(d["system"])
            if d.get("prompt") and not initial_user:
                initial_user = str(d["prompt"])
        elif k == "seat" and not system:
            inst = ((d.get("agent") or {}).get("instructions")) or ""
            if inst:
                system = str(inst)
        elif k == "direct_input" and d.get("role") == "user" and not initial_user:
            initial_user = str(d.get("content") or "")

    messages: list[Message] = []
    if initial_user:
        messages.append(Message(role="user", content=initial_user))

    if runner_kind == "direct":
        _replay_direct_records(
            records[conv_start:target_req_idx], messages, playbook_digest
        )
    elif runner_kind == "antigravity":
        _replay_antigravity_records(
            records[conv_start:target_req_idx], messages, playbook_digest
        )
    elif runner_kind == "claude":
        _replay_claude_records(
            records[conv_start:target_req_idx], messages, playbook_digest
        )
    elif runner_kind == "codex":
        _replay_codex_records(
            records[conv_start:target_req_idx], messages, playbook_digest
        )
    else:
        _replay_fallback_req_resp(
            records[conv_start:target_req_idx], messages, playbook_digest
        )

    # Ensure prefix ends on a user or tool message (never a dangling assistant turn
    # that corresponds to the target decision itself).
    while len(messages) > 1 and messages[-1].role == "assistant":
        messages.pop()

    return system, messages


def _replay_direct_records(
    slice_recs: list[dict[str, Any]],
    messages: list[Message],
    playbook_digest: str | None,
) -> None:
    pending_thinking: list[str] = []
    pending_text: list[str] = []
    pending_calls: list[ToolCall] = []
    call_meta: dict[str, tuple[str, dict[str, Any]]] = {}

    def flush_assistant() -> None:
        if pending_thinking or pending_text or pending_calls:
            messages.append(
                Message(
                    role="assistant",
                    content="\n".join(pending_text).strip(),
                    thinking="\n".join(pending_thinking).strip() or None,
                    tool_calls=list(pending_calls),
                )
            )
            pending_thinking.clear()
            pending_text.clear()
            pending_calls.clear()

    first_user_seen = bool(messages)
    for rec in slice_recs:
        kind = rec.get("kind")
        d = rec.get("data") or {}
        if kind == "direct_input":
            if d.get("role") == "user":
                if not first_user_seen:
                    messages.append(Message(role="user", content=str(d.get("content") or "")))
                    first_user_seen = True
                elif messages and messages[0].content != str(d.get("content") or ""):
                    flush_assistant()
                    messages.append(Message(role="user", content=str(d.get("content") or "")))
            elif "call_id" in d and "output" in d:
                flush_assistant()
                cid = str(d["call_id"])
                tname, targs = call_meta.get(cid, ("tool", {}))
                fref = _extract_playbook_file_ref(tname, targs, playbook_digest)
                messages.append(
                    Message(
                        role="tool",
                        tool_results=[
                            ToolResult(
                                call_id=cid,
                                name=tname,
                                content=str(d.get("output") or ""),
                                ok=True,
                                file_ref=fref,
                            )
                        ],
                    )
                )
        elif kind == "native_event" and d.get("type") == "item.completed":
            item = d.get("item") or {}
            itype = item.get("type")
            if itype == "reasoning":
                txt = item.get("text") or ""
                if not txt and isinstance(item.get("summary"), list):
                    txt = "\n".join(
                        s.get("text", "") for s in item["summary"] if isinstance(s, dict)
                    )
                if txt:
                    pending_thinking.append(str(txt))
            elif itype == "agent_message" and item.get("text"):
                pending_text.append(str(item["text"]))
            elif itype == "function_call":
                cid = str(item.get("call_id") or item.get("id") or f"call_{len(call_meta)+1}")
                tname = _normalize_tool_name(str(item.get("name") or "tool"))
                targs = _clean_arguments(item.get("arguments"))
                call_meta[cid] = (tname, targs)
                pending_calls.append(ToolCall(id=cid, name=tname, arguments=targs))
    # Do NOT flush dangling pending_calls from the target turn!


def _replay_antigravity_records(
    slice_recs: list[dict[str, Any]],
    messages: list[Message],
    playbook_digest: str | None,
) -> None:
    pending_thought: list[str] = []
    pending_req: tuple[str, dict[str, Any]] | None = None
    call_seq = 0

    for rec in slice_recs:
        kind = rec.get("kind")
        d = rec.get("data") or {}
        if kind == "request" and d.get("source") == "dominion":
            tname = _normalize_tool_name(str(d.get("tool") or "step"))
            targs = _clean_arguments(d.get("arguments"))
            pending_req = (tname, targs)
        elif kind == "response" and d.get("source") == "dominion":
            tname = _normalize_tool_name(str(d.get("tool") or "step"))
            if pending_req is not None:
                tname, targs = pending_req
                pending_req = None
            else:
                targs = {}
            call_seq += 1
            cid = f"agy_{call_seq}"
            rep = d.get("reply") or {}
            txt = str(rep.get("text") or "")
            messages.append(
                Message(
                    role="assistant",
                    thinking="".join(pending_thought).strip() or None,
                    tool_calls=[ToolCall(id=cid, name=tname, arguments=targs)],
                )
            )
            pending_thought.clear()
            messages.append(
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(
                            call_id=cid,
                            name=tname,
                            content=txt,
                            ok=bool(rep.get("ok", True)),
                        )
                    ],
                )
            )
        elif kind == "native_event" and d.get("event") == "step_update":
            su = d.get("step_update") or {}
            stype = su.get("step_type")
            if stype == "agent_thought" and su.get("text_delta"):
                pending_thought.append(str(su["text_delta"]))
            elif stype == "tool" and su.get("state") == "DONE":
                ti = su.get("tool_info") or {}
                raw_name = str(ti.get("name") or su.get("tool_name") or "")
                # Dominion MCP tools are handled via cleaner request/response pairs above
                if raw_name.startswith("mcp_dominion_"):
                    continue
                tname = _normalize_tool_name(raw_name)
                targs = _clean_arguments(ti.get("parameters"))
                output = str(ti.get("output") or "")
                call_seq += 1
                cid = f"agy_{call_seq}"
                fref = _extract_playbook_file_ref(tname, targs, playbook_digest)
                messages.append(
                    Message(
                        role="assistant",
                        thinking="".join(pending_thought).strip() or None,
                        tool_calls=[ToolCall(id=cid, name=tname, arguments=targs)],
                    )
                )
                pending_thought.clear()
                messages.append(
                    Message(
                        role="tool",
                        tool_results=[
                            ToolResult(
                                call_id=cid,
                                name=tname,
                                content=output,
                                ok=True,
                                file_ref=fref,
                            )
                        ],
                    )
                )


def _replay_claude_records(
    slice_recs: list[dict[str, Any]],
    messages: list[Message],
    playbook_digest: str | None,
) -> None:
    call_meta: dict[str, tuple[str, dict[str, Any]]] = {}
    seen_msg_ids: set[str] = set()

    for rec in slice_recs:
        if rec.get("kind") != "native_event":
            continue
        d = rec.get("data") or {}
        ev_type = d.get("type")
        if ev_type == "assistant":
            msg = d.get("message") or {}
            mid = msg.get("id")
            if mid and mid in seen_msg_ids:
                continue
            if mid:
                seen_msg_ids.add(str(mid))
            thinking_parts: list[str] = []
            text_parts: list[str] = []
            tcalls: list[ToolCall] = []
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                bt = blk.get("type")
                if bt == "thinking" and blk.get("thinking"):
                    thinking_parts.append(str(blk["thinking"]))
                elif bt == "text" and blk.get("text"):
                    text_parts.append(str(blk["text"]))
                elif bt == "tool_use":
                    cid = str(blk.get("id") or f"claude_{len(call_meta)+1}")
                    tname = _normalize_tool_name(str(blk.get("name") or "tool"))
                    targs = _clean_arguments(blk.get("input"))
                    call_meta[cid] = (tname, targs)
                    tcalls.append(ToolCall(id=cid, name=tname, arguments=targs))
            if thinking_parts or text_parts or tcalls:
                messages.append(
                    Message(
                        role="assistant",
                        content="\n".join(text_parts).strip(),
                        thinking="\n".join(thinking_parts).strip() or None,
                        tool_calls=tcalls,
                    )
                )
        elif ev_type == "user":
            msg = d.get("message") or {}
            tresults: list[ToolResult] = []
            text_parts = []
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_result":
                    cid = str(blk.get("tool_use_id") or "")
                    tname, targs = call_meta.get(cid, ("tool", {}))
                    raw_c = blk.get("content")
                    if isinstance(raw_c, list):
                        content = "\n".join(
                            str(p.get("text", "")) for p in raw_c if isinstance(p, dict)
                        )
                    else:
                        content = str(raw_c or "")
                    fref = _extract_playbook_file_ref(tname, targs, playbook_digest)
                    tresults.append(
                        ToolResult(
                            call_id=cid,
                            name=tname,
                            content=content,
                            ok=not bool(blk.get("is_error", False)),
                            file_ref=fref,
                        )
                    )
                elif blk.get("type") == "text" and blk.get("text"):
                    text_parts.append(str(blk["text"]))
            if tresults or text_parts:
                messages.append(
                    Message(
                        role="tool" if tresults and not text_parts else "user",
                        content="\n".join(text_parts).strip(),
                        tool_results=tresults,
                    )
                )


def _replay_codex_records(
    slice_recs: list[dict[str, Any]],
    messages: list[Message],
    playbook_digest: str | None,
) -> None:
    pending_thinking: list[str] = []
    pending_text: list[str] = []

    for rec in slice_recs:
        if rec.get("kind") != "native_event":
            continue
        d = rec.get("data") or {}
        if d.get("type") != "item.completed":
            continue
        item = d.get("item") or {}
        itype = item.get("type")
        if itype == "reasoning" and item.get("text"):
            pending_thinking.append(str(item["text"]))
        elif itype == "agent_message" and item.get("text"):
            pending_text.append(str(item["text"]))
        elif itype == "mcp_tool_call":
            cid = str(item.get("id") or f"codex_{len(messages)}")
            tname = _normalize_tool_name(str(item.get("tool") or "tool"))
            targs = _clean_arguments(item.get("arguments"))
            res = item.get("result") or {}
            content_list = res.get("content") if isinstance(res, dict) else None
            if isinstance(content_list, list):
                content = "\n".join(
                    str(c.get("text", "")) for c in content_list if isinstance(c, dict)
                )
            else:
                content = str(res or item.get("error") or "")
            messages.append(
                Message(
                    role="assistant",
                    content="\n".join(pending_text).strip(),
                    thinking="\n".join(pending_thinking).strip() or None,
                    tool_calls=[ToolCall(id=cid, name=tname, arguments=targs)],
                )
            )
            pending_thinking.clear()
            pending_text.clear()
            messages.append(
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(
                            call_id=cid,
                            name=tname,
                            content=content,
                            ok=item.get("error") is None,
                        )
                    ],
                )
            )
        elif itype == "command_execution":
            cid = str(item.get("id") or f"codex_cmd_{len(messages)}")
            cmd = str(item.get("command") or "")
            out = str(item.get("aggregated_output") or "")
            messages.append(
                Message(
                    role="assistant",
                    content="\n".join(pending_text).strip(),
                    thinking="\n".join(pending_thinking).strip() or None,
                    tool_calls=[ToolCall(id=cid, name="shell", arguments={"command": cmd})],
                )
            )
            pending_thinking.clear()
            pending_text.clear()
            messages.append(
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(
                            call_id=cid,
                            name="shell",
                            content=out,
                            ok=(item.get("exit_code", 0) == 0),
                        )
                    ],
                )
            )


def _replay_fallback_req_resp(
    slice_recs: list[dict[str, Any]],
    messages: list[Message],
    playbook_digest: str | None,
) -> None:
    pending: tuple[str, dict[str, Any]] | None = None
    seq = 0
    for rec in slice_recs:
        kind = rec.get("kind")
        d = rec.get("data") or {}
        if kind == "request":
            pending = (_normalize_tool_name(str(d.get("tool") or "tool")), _clean_arguments(d.get("arguments")))
        elif kind == "response":
            tname, targs = pending or (_normalize_tool_name(str(d.get("tool") or "tool")), {})
            pending = None
            seq += 1
            cid = f"req_{seq}"
            rep = d.get("reply") or {}
            fref = _extract_playbook_file_ref(tname, targs, playbook_digest)
            messages.append(
                Message(role="assistant", tool_calls=[ToolCall(id=cid, name=tname, arguments=targs)])
            )
            messages.append(
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(
                            call_id=cid,
                            name=tname,
                            content=str(rep.get("text") or ""),
                            ok=bool(rep.get("ok", True)),
                            file_ref=fref,
                        )
                    ],
                )
            )


def extract_case(
    archive_path: Path,
    decision_selector: str,
    case_id: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    best: list[str] | None = None,
    acceptable: list[str] | None = None,
    blunder: list[str] | None = None,
    rubric_notes: str = "",
) -> DecisionCase:
    """Slice an `interactions.jsonl` archive into a self-contained `DecisionCase`."""
    resolved = resolve_archive_path(archive_path)
    records = _load_records(resolved)
    decisions = list_decisions(resolved)
    chosen_dec = _select_decision(decisions, decision_selector)
    target_idx = chosen_dec.record_index

    runner_kind = _detect_runner_kind(records)
    conv_start = _find_conversation_start(records)

    # Extract setup & seat metadata
    setup_data: dict[str, Any] = {}
    seat_agent: dict[str, Any] = {}
    seat_job: dict[str, Any] = {}
    for rec in records[:20]:
        if rec.get("kind") == "setup":
            setup_data = rec.get("data") or {}
        elif rec.get("kind") == "seat":
            d = rec.get("data") or {}
            seat_agent = d.get("agent") or {}
            seat_job = d.get("job") or {}

    playbook_meta = setup_data.get("playbook") or {}
    playbook_digest = playbook_meta.get("digest")

    # Accumulate structured game state up to target_idx
    latest_view: dict[str, Any] | None = None
    latest_clock: dict[str, Any] | None = None
    glossary: dict[str, dict[str, Any]] = {}
    log_by_seq: dict[int, dict[str, Any]] = {}
    card_ratings_table: str | None = None
    analyst_notes: list[str] = []

    for rec in records[:target_idx]:
        kind = rec.get("kind")
        d = rec.get("data") or {}
        if kind == "native_request":
            rt = _extract_card_ratings_table(str(d.get("prompt") or ""))
            if rt:
                card_ratings_table = rt
        elif kind == "direct_input" and d.get("role") == "user":
            rt = _extract_card_ratings_table(str(d.get("content") or ""))
            if rt:
                card_ratings_table = rt
        elif kind == "response":
            rep = d.get("reply") or {}
            txt = str(rep.get("text") or "")
            if d.get("source") == "playbook" and d.get("tool") == "card_ratings":
                rt = _extract_card_ratings_table(txt)
                if rt:
                    card_ratings_table = rt
            if d.get("source") == "dominion":
                for line in txt.splitlines():
                    if re.search(r"^(Opening analyst|Strategy note|ANALYST)", line, re.IGNORECASE):
                        if line not in analyst_notes:
                            analyst_notes.append(line)
                rj = rep.get("json")
                if isinstance(rj, dict):
                    if isinstance(rj.get("clock"), dict):
                        latest_clock = rj["clock"]
                    if isinstance(rj.get("glossary"), list):
                        for card in rj["glossary"]:
                            if isinstance(card, dict) and card.get("name"):
                                glossary[str(card["name"])] = card
                    view = _extract_view(rj)
                    if view is not None:
                        latest_view = view
                        for entry in view.get("sinceLastDecision") or []:
                            if isinstance(entry, dict) and "seq" in entry:
                                log_by_seq[int(entry["seq"])] = entry
                        for entry in view.get("log") or []:
                            if isinstance(entry, dict) and "seq" in entry:
                                log_by_seq[int(entry["seq"])] = entry

    system, messages = _reconstruct_prefix_messages(
        records, runner_kind, conv_start, target_idx, playbook_digest
    )

    system_refs: list[FileRef] = []
    if LIVE_DECISIONS_HEADING in system:
        system_refs.append(
            FileRef(
                repo=PLAYBOOK_REPO,
                path=LIVE_DECISIONS_PATH,
                digest=playbook_digest,
                section=LIVE_DECISIONS_HEADING,
                stop_markers=list(LIVE_DECISIONS_STOP_MARKERS),
            )
        )

    target_req = records[target_idx]["data"]
    target_tool = _normalize_tool_name(str(target_req.get("tool") or "step"))
    target_args = _clean_arguments(target_req.get("arguments"))
    target_dec = (latest_view or {}).get("decision") if isinstance(latest_view, dict) else {}
    if not isinstance(target_dec, dict):
        target_dec = {}

    observed_canonical = _canonical_from_request(target_tool, target_args, target_dec)
    observed = ObservedAction(
        tool=target_tool,
        arguments=target_args,
        canonical=observed_canonical,
        rationale=str(target_args.get("why") or ""),
        model=setup_data.get("model") or seat_agent.get("model"),
        harness=setup_data.get("program") or seat_agent.get("program") or runner_kind,
        agent_name=setup_data.get("agent"),
        source_archive=resolved.parent.name,
    )

    entries: list[RubricEntry] = []
    if best:
        entries.append(RubricEntry(match=list(best), tier="best", score=1.0))
    if acceptable:
        entries.append(RubricEntry(match=list(acceptable), tier="acceptable", score=0.5))
    if blunder:
        entries.append(RubricEntry(match=list(blunder), tier="blunder", score=0.0))
    if not entries:
        # Placeholder rubric marking the observed move so the case validates and can be refined.
        entries.append(
            RubricEntry(
                match=[observed_canonical],
                tier="blunder",
                score=0.0,
                note="Observed action from source archive (edit rubric in case.json).",
            )
        )

    ordered_log = [log_by_seq[s] for s in sorted(log_by_seq)]
    state: dict[str, Any] = {
        "view": latest_view,
        "clock": latest_clock,
        "glossary": sorted(glossary.values(), key=lambda c: str(c.get("name", ""))),
        "log": ordered_log,
        "card_ratings": card_ratings_table,
        "analyst_notes": analyst_notes,
    }

    target_info: dict[str, Any] = {
        "decision_id": target_dec.get("id") or chosen_dec.decision_id,
        "prompt": target_dec.get("prompt") or chosen_dec.prompt,
        "kind": target_dec.get("kind"),
        "min": target_dec.get("min", 1),
        "max": target_dec.get("max", 1),
        "ordered": bool(target_dec.get("ordered", False)),
        "nameAny": bool(target_dec.get("nameAny", False)),
        "options": target_dec.get("options") or [],
    }

    turn_obj = (latest_view or {}).get("turn") if isinstance(latest_view, dict) else {}
    game_obj = (latest_view or {}).get("game") if isinstance(latest_view, dict) else {}
    auto_title = (
        title
        or f"Turn {turn_obj.get('number', '?')}: {target_info['prompt'] or observed_canonical}"
    )

    return DecisionCase(
        id=case_id,
        title=auto_title,
        domain="dominion",
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        tags=list(tags or []),
        system=system,
        system_refs=system_refs,
        messages=messages,
        target=target_info,
        state=state,
        observed=observed,
        rubric=Rubric(entries=entries, notes=rubric_notes),
        metadata={
            "game_id": game_obj.get("id") or seat_job.get("game_id"),
            "kingdom": game_obj.get("kingdom") or [],
            "landscapes": game_obj.get("landscapes") or [],
            "turn": turn_obj.get("number"),
            "decision_seq": chosen_dec.seq_index,
            "source_playbook": playbook_meta,
            "source_runner": runner_kind,
        },
    )


def _fmt_zone_counts(zone: dict[str, Any] | None) -> str:
    if not isinstance(zone, dict):
        return "0"
    cnt = zone.get("count")
    known = zone.get("known") or {}
    unknown = int(zone.get("unknown") or 0)
    parts = [f"{v} {k}" if v != 1 else k for k, v in sorted(known.items())]
    if unknown:
        parts.append(f"{unknown} unknown")
    inside = ", ".join(parts)
    if cnt is None:
        return inside or "empty"
    return f"{cnt} ({inside})" if inside else str(cnt)


def _fmt_cost(cost: dict[str, Any] | None) -> str:
    if not isinstance(cost, dict):
        return "-"
    parts: list[str] = []
    if cost.get("coins") is not None:
        parts.append(f"${cost['coins']}")
    if cost.get("potions"):
        parts.append(f"{cost['potions']}P")
    if cost.get("debt"):
        parts.append(f"{cost['debt']}D")
    return "+".join(parts) or "$0"


def render_clean_state_prompt(
    case: DecisionCase,
    *,
    include_analyst: bool = True,
) -> str:
    """Render a history-free clean-state Dominion prompt from `case.state`."""
    state = case.state
    view = state.get("view") or {}
    game = view.get("game") or {}
    turn = view.get("turn") or {}
    you = view.get("you") or {}
    opponents = view.get("opponents") or []
    supply = view.get("supply") or []
    landscapes = view.get("landscapes") or []
    lasting = view.get("lasting") or []
    trash = view.get("trash") or {}
    target = case.target

    lines: list[str] = [
        f"GAME {game.get('id', '?')}: turn {turn.get('number', '?')}, "
        f"{'your turn' if turn.get('yourTurn') else turn.get('activePlayer', '?')}, "
        f"actions {turn.get('actions', 0)}, buys {turn.get('buys', 0)}, "
        f"coins {turn.get('coins', 0)}"
        + (f", debt {turn.get('debt')}" if turn.get("debt") else ""),
        "",
        f"YOU: {you.get('name', 'You')} ({you.get('vp', 0)} VP)",
        f"  hand: {_fmt_zone_counts(you.get('hand'))}",
        f"  in play: {_fmt_zone_counts(you.get('inPlay'))}",
        f"  deck: {_fmt_zone_counts(you.get('deck'))}",
        f"  discard: {_fmt_zone_counts(you.get('discard'))}",
        f"  owned: {_fmt_zone_counts(you.get('owned'))}",
    ]
    if you.get("otherZones"):
        for zname, zdata in sorted(you["otherZones"].items()):
            lines.append(f"  {zname}: {_fmt_zone_counts(zdata)}")
    if you.get("tokens"):
        lines.append(f"  tokens: {json.dumps(you['tokens'])}")
    if you.get("counters"):
        lines.append(f"  counters: {json.dumps(you['counters'])}")

    for opp in opponents:
        lines.extend(
            [
                f"OPPONENT: {opp.get('name', '?')} ({opp.get('vp', 0)} VP)",
                f"  hand: {_fmt_zone_counts(opp.get('hand'))}",
                f"  in play: {_fmt_zone_counts(opp.get('inPlay'))}",
                f"  deck: {_fmt_zone_counts(opp.get('deck'))}",
                f"  discard: {_fmt_zone_counts(opp.get('discard'))}",
                f"  owned: {_fmt_zone_counts(opp.get('owned'))}",
            ]
        )
        if opp.get("otherZones"):
            for zname, zdata in sorted(opp["otherZones"].items()):
                lines.append(f"  {zname}: {_fmt_zone_counts(zdata)}")
        if opp.get("tokens"):
            lines.append(f"  tokens: {json.dumps(opp['tokens'])}")
        if opp.get("counters"):
            lines.append(f"  counters: {json.dumps(opp['counters'])}")

    lines.append("")
    lines.append("SUPPLY")
    for pile in supply:
        toks = pile.get("tokens") or {}
        tok_str = f" tokens={toks}" if toks else ""
        lines.append(
            f"  {pile.get('card')}: {_fmt_cost(pile.get('cost'))} ({pile.get('count')} left){tok_str}"
        )

    if landscapes:
        lines.append("")
        lines.append("LANDSCAPES")
        for ls in landscapes:
            c = f" ({_fmt_cost(ls.get('cost'))})" if ls.get("cost") else ""
            lines.append(f"  {ls.get('card')} [{ls.get('kind', '')}]{c}")

    if lasting:
        lines.append("")
        lines.append("LASTING EFFECTS")
        for le in lasting:
            lines.append(f"  {le.get('card')} (owner seat {le.get('owner')})")

    if trash and trash.get("count"):
        lines.append("")
        lines.append(f"TRASH: {_fmt_zone_counts(trash)}")

    log_entries = state.get("log") or []
    if log_entries:
        lines.append("")
        lines.append("GAME LOG")
        for entry in log_entries:
            txt = entry.get("text", "")
            if txt and entry.get("type") != "decision":
                lines.append(f"  {entry.get('seq')}: {txt}")

    glossary = state.get("glossary") or []
    if glossary:
        lines.append("")
        lines.append("CARD REFERENCE")
        for card in glossary:
            types = " - ".join(card.get("types") or [])
            lines.append(
                f"  {card.get('name')} ({_fmt_cost(card.get('cost'))}) [{types}]: {card.get('text', '')}"
            )

    if state.get("card_ratings"):
        lines.append("")
        lines.append("CARD RATINGS")
        lines.append(state["card_ratings"])

    if include_analyst and state.get("analyst_notes"):
        lines.append("")
        lines.append("ANALYST NOTES")
        lines.extend(state["analyst_notes"])

    lines.append("")
    lines.append(f"DECISION {target.get('decision_id')}: {target.get('prompt')}")
    lines.append(f"  choose {target.get('min', 1)}-{target.get('max', 1)}")
    for opt in target.get("options") or []:
        lines.append(f"    {opt.get('index')}: {_option_label(opt)}")

    lines.append("")
    lines.append(replay_instruction_for(case))
    return "\n".join(lines)


def replay_instruction_for(case: DecisionCase) -> str:
    dec_id = case.target.get("decision_id", "")
    min_c = case.target.get("min", 1)
    max_c = case.target.get("max", 1)
    return (
        f"Answer the open decision `{dec_id}` (choose {min_c}-{max_c}) right now. "
        "Output ONLY a single JSON object with keys `decision`, `indices`, `expect`, and `why` "
        "(plus `name` only if `nameAny` is true). Pick legal option index(es) from the DECISION list above."
    )


def normalize_action(
    parsed: dict[str, Any] | None,
    target: dict[str, Any],
) -> tuple[str, bool, str | None]:
    """Validate and canonicalize a model's JSON / tool-call decision against `target`."""
    if not isinstance(parsed, dict):
        return "", False, "no parsed decision object"

    options = target.get("options") or []
    by_idx = {int(o["index"]): o for o in options if isinstance(o, dict) and "index" in o}
    by_label = {_option_label(o).lower(): o for o in options if isinstance(o, dict)}

    if target.get("nameAny") and parsed.get("name"):
        return f"Name {parsed['name']}", True, None

    raw_indices = parsed.get("indices")
    raw_expect = parsed.get("expect")

    indices: list[int] = []
    if isinstance(raw_indices, list):
        for item in raw_indices:
            try:
                indices.append(int(item))
            except (TypeError, ValueError):
                return str(raw_indices), False, f"non-integer index {item!r}"
    elif isinstance(raw_expect, list) and raw_expect:
        # Recover indices from expect labels if indices was omitted
        for lbl in raw_expect:
            opt = by_label.get(str(lbl).strip().lower())
            if opt is None:
                return " + ".join(str(x) for x in raw_expect), False, f"unknown expect label {lbl!r}"
            indices.append(int(opt["index"]))
    else:
        return "", False, "missing indices"

    min_c = int(target.get("min", 0))
    max_c = int(target.get("max", 1))
    if not (min_c <= len(indices) <= max_c):
        return str(indices), False, f"chosen count {len(indices)} outside [{min_c}, {max_c}]"

    if not indices:
        return "Pass / None", True, None

    labels: list[str] = []
    for idx in indices:
        opt = by_idx.get(idx)
        if opt is None:
            return f"#{idx}", False, f"index {idx} not in legal options"
        labels.append(_option_label(opt))

    # Sanity-check expect if provided: catch index/label mismatches (like dominion/play@1 does!)
    if isinstance(raw_expect, list) and len(raw_expect) == len(labels):
        for exp, actual in zip(raw_expect, labels):
            e = str(exp).strip().lower()
            a = actual.strip().lower()
            if e and e not in a and a not in e:
                return (
                    f"{actual} (expect mismatch: {exp})",
                    False,
                    f"expect {exp!r} does not match option {actual!r}",
                )

    return " + ".join(labels), True, None


def patch_playbook(
    case: DecisionCase,
    playbook_root: Path,
    rev: str | None = None,
) -> tuple[DecisionCase, list[str]]:
    return patch_case_files(case, PLAYBOOK_REPO, playbook_root, rev=rev)


def strip_analyst_notes(case: DecisionCase) -> tuple[DecisionCase, int]:
    return strip_matching_lines(case, r"^(Opening analyst|Strategy note|ANALYST)")
