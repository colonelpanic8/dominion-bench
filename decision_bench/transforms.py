"""Composable counterfactual transforms over a `DecisionCase`."""

from __future__ import annotations

import copy
import difflib
import json
import re
import subprocess
from pathlib import Path

from .ir import DecisionCase, FileRef


def read_repo_file(repo_root: Path, rel_path: str, rev: str | None = None) -> str:
    """Read `rel_path` from `repo_root` (working tree, or a git revision)."""
    clean_rel = rel_path.lstrip("/")
    if rev is None or rev.upper() in ("WORKTREE", "WORKING", "WT"):
        return (repo_root / clean_rel).read_text(encoding="utf-8")
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{rev}:{clean_rel}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git show {rev}:{clean_rel} failed in {repo_root}: {proc.stderr.strip()}"
        )
    return proc.stdout


def replace_markdown_section(
    text: str,
    heading: str,
    replacement: str,
    stop_markers: list[str] | None = None,
) -> tuple[str, bool]:
    """Replace a markdown heading section inside `text` with `replacement`.

    Stops at the next markdown heading of the same or higher level, or at any
    substring in `stop_markers` (preserving the stop marker and everything after).
    """
    needle = heading.strip()
    m = re.search(rf"(?m)^{re.escape(needle)}\s*$", text)
    if not m:
        return text, False

    start = m.start()
    level = len(needle) - len(needle.lstrip("#"))
    after_heading = m.end()

    end = len(text)
    if level > 0:
        next_h = re.search(rf"(?m)^#{{1,{level}}}\s+", text[after_heading:])
        if next_h:
            end = min(end, after_heading + next_h.start())

    for marker in stop_markers or []:
        if not marker:
            continue
        pos = text.find(marker, after_heading)
        if pos != -1:
            end = min(end, pos)

    prefix = text[:start]
    suffix = text[end:]
    body = replacement.strip()
    sep = ""
    if suffix:
        # Preserve inline trailing sentence (like Antigravity's tool-names suffix)
        # with a single space if suffix starts on the same line, else blank line.
        if suffix.startswith("\n"):
            sep = "\n"
        elif suffix[0].isspace():
            sep = ""
        else:
            sep = " "
    return prefix + body + sep + suffix, True


def patch_case_files(
    case: DecisionCase,
    repo_name: str,
    repo_root: Path,
    rev: str | None = None,
) -> tuple[DecisionCase, list[str]]:
    """Patch matching `system_refs` and `ToolResult.file_ref` entries from `repo_root`."""
    patched = copy.deepcopy(case)
    applied: list[str] = []
    cache: dict[str, str] = {}

    def get_file(path: str) -> str:
        if path not in cache:
            cache[path] = read_repo_file(repo_root, path, rev=rev)
        return cache[path]

    rev_label = rev or "working-tree"

    for ref in patched.system_refs:
        if ref.repo != repo_name:
            continue
        new_content = get_file(ref.path)
        if ref.section:
            new_sys, ok = replace_markdown_section(
                patched.system,
                ref.section,
                new_content,
                stop_markers=ref.stop_markers,
            )
            if ok:
                patched.system = new_sys
                applied.append(f"system[{ref.section}] <- {ref.path}@{rev_label}")
            # Some runners (e.g. Antigravity) also embed the brief inside the initial user prompt.
            for msg_idx, msg in enumerate(patched.messages):
                if msg.role == "user" and ref.section in msg.content:
                    new_msg, msg_ok = replace_markdown_section(
                        msg.content,
                        ref.section,
                        new_content,
                        stop_markers=ref.stop_markers,
                    )
                    if msg_ok:
                        msg.content = new_msg
                        applied.append(
                            f"messages[{msg_idx}][{ref.section}] <- {ref.path}@{rev_label}"
                        )
        else:
            patched.system = new_content
            applied.append(f"system <- {ref.path}@{rev_label}")

    for msg_idx, msg in enumerate(patched.messages):
        for tr in msg.tool_results:
            ref: FileRef | None = tr.file_ref
            if ref is None or ref.repo != repo_name:
                continue
            new_content = get_file(ref.path)
            tr.content = new_content
            applied.append(f"messages[{msg_idx}].tool_result({tr.name}) <- {ref.path}@{rev_label}")

    return patched, applied


def strip_thinking(case: DecisionCase) -> DecisionCase:
    """Remove prior assistant thinking/reasoning traces from the prefix."""
    out = copy.deepcopy(case)
    for msg in out.messages:
        msg.thinking = None
    return out


def strip_assistant_prose(case: DecisionCase) -> DecisionCase:
    """Remove prior assistant free-text prose (keeping tool calls intact)."""
    out = copy.deepcopy(case)
    for msg in out.messages:
        if msg.role == "assistant":
            msg.content = ""
    return out


def strip_matching_lines(case: DecisionCase, pattern: str) -> tuple[DecisionCase, int]:
    """Remove lines matching regex `pattern` from user/tool messages (e.g. analyst notes)."""
    rx = re.compile(pattern, re.IGNORECASE)
    out = copy.deepcopy(case)
    removed = 0

    def filter_text(text: str) -> str:
        nonlocal removed
        kept: list[str] = []
        for line in text.splitlines():
            if rx.search(line):
                removed += 1
            else:
                kept.append(line)
        return "\n".join(kept)

    for msg in out.messages:
        if msg.role == "user" and msg.content:
            msg.content = filter_text(msg.content)
        for tr in msg.tool_results:
            if tr.content:
                tr.content = filter_text(tr.content)
    return out, removed


def replace_text(case: DecisionCase, old: str, new: str) -> tuple[DecisionCase, int]:
    """Replace literal `old` with `new` across system prompt and message contents."""
    out = copy.deepcopy(case)
    count = 0
    if old in out.system:
        count += out.system.count(old)
        out.system = out.system.replace(old, new)
    for msg in out.messages:
        if old in msg.content:
            count += msg.content.count(old)
            msg.content = msg.content.replace(old, new)
        for tr in msg.tool_results:
            if old in tr.content:
                count += tr.content.count(old)
                tr.content = tr.content.replace(old, new)
    return out, count


def render_transcript_prompt(
    case: DecisionCase,
    replay_instruction: str,
    include_thinking: bool = True,
) -> str:
    """Serialize a multi-turn `DecisionCase` prefix into a single prompt string.

    Used by single-shot CLI backends (`agy`, `claude`, `codex`) when native
    multi-turn API message replay is not available.
    """
    parts: list[str] = []
    for idx, msg in enumerate(case.messages):
        if idx == 0 and msg.role == "user" and not msg.tool_results:
            parts.append(msg.content.strip())
            continue

        if msg.role == "user":
            if msg.content:
                parts.append(f"--- USER ---\n{msg.content.strip()}")
            for tr in msg.tool_results:
                status = "" if tr.ok else " [ERROR]"
                parts.append(f"--- TOOL RESULT ({tr.name}{status}) ---\n{tr.content.strip()}")
        elif msg.role == "assistant":
            blocks: list[str] = []
            if include_thinking and msg.thinking:
                blocks.append(f"<thinking>\n{msg.thinking.strip()}\n</thinking>")
            if msg.content:
                blocks.append(msg.content.strip())
            for tc in msg.tool_calls:
                args_str = json.dumps(tc.arguments, ensure_ascii=False)
                blocks.append(f"[tool_call: {tc.name}({args_str})]")
            if blocks:
                parts.append("--- ASSISTANT (PRIOR TURN) ---\n" + "\n".join(blocks))
        elif msg.role == "tool":
            for tr in msg.tool_results:
                status = "" if tr.ok else " [ERROR]"
                parts.append(f"--- TOOL RESULT ({tr.name}{status}) ---\n{tr.content.strip()}")

    parts.append(f"--- NEXT DECISION (YOUR TURN NOW) ---\n{replay_instruction.strip()}")
    return "\n\n".join(parts)


def unified_system_diff(before: DecisionCase, after: DecisionCase) -> str:
    """Return a unified diff of system prompt changes between two cases."""
    diff = difflib.unified_diff(
        before.system.splitlines(keepends=True),
        after.system.splitlines(keepends=True),
        fromfile="original/system",
        tofile="patched/system",
        n=2,
    )
    return "".join(diff)
