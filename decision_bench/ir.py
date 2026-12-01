"""Domain-agnostic Intermediate Representation (IR) for decision-point benchmarks.

A `DecisionCase` captures the exact context fed to an agent immediately before
a decision point, plus optional structured state (for history-free clean-state
replay), the originally observed action, and a tiered grading rubric.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CASE_SCHEMA_VERSION = "decision-bench@1"
VALID_ROLES = {"user", "assistant", "tool"}
DEFAULT_TIER_SCORES = {
    "best": 1.0,
    "acceptable": 0.5,
    "blunder": 0.0,
}


@dataclass
class FileRef:
    """Tracks where a system-prompt section or tool result came from on disk.

    Enables counterfactual file patching (e.g., swapping a playbook file from
    another git revision without mutating the captured case).
    """

    repo: str
    path: str
    commit: str | None = None
    digest: str | None = None
    section: str | None = None
    stop_markers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"repo": self.repo, "path": self.path}
        if self.commit is not None:
            out["commit"] = self.commit
        if self.digest is not None:
            out["digest"] = self.digest
        if self.section is not None:
            out["section"] = self.section
        if self.stop_markers:
            out["stop_markers"] = list(self.stop_markers)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileRef":
        return cls(
            repo=data["repo"],
            path=data["path"],
            commit=data.get("commit"),
            digest=data.get("digest"),
            section=data.get("section"),
            stop_markers=list(data.get("stop_markers", [])),
        )


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolCall":
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            arguments=dict(data.get("arguments") or {}),
        )


@dataclass
class ToolResult:
    call_id: str
    name: str
    content: str
    ok: bool = True
    file_ref: FileRef | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "call_id": self.call_id,
            "name": self.name,
            "content": self.content,
            "ok": self.ok,
        }
        if self.file_ref is not None:
            out["file_ref"] = self.file_ref.to_dict()
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolResult":
        ref = data.get("file_ref")
        return cls(
            call_id=str(data["call_id"]),
            name=str(data.get("name", "")),
            content=str(data.get("content", "")),
            ok=bool(data.get("ok", True)),
            file_ref=FileRef.from_dict(ref) if ref else None,
        )


@dataclass
class Message:
    role: str
    content: str = ""
    thinking: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.content:
            out["content"] = self.content
        if self.thinking:
            out["thinking"] = self.thinking
        if self.tool_calls:
            out["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.tool_results:
            out["tool_results"] = [tr.to_dict() for tr in self.tool_results]
        if self.metadata:
            out["metadata"] = self.metadata
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Message":
        return cls(
            role=data["role"],
            content=str(data.get("content", "")),
            thinking=data.get("thinking"),
            tool_calls=[ToolCall.from_dict(tc) for tc in data.get("tool_calls", [])],
            tool_results=[ToolResult.from_dict(tr) for tr in data.get("tool_results", [])],
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class RubricEntry:
    match: list[str]
    tier: str
    score: float
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "match": list(self.match),
            "tier": self.tier,
            "score": self.score,
        }
        if self.note:
            out["note"] = self.note
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RubricEntry":
        tier = data["tier"]
        score = float(data.get("score", DEFAULT_TIER_SCORES.get(tier, 0.25)))
        return cls(
            match=list(data.get("match", [])),
            tier=tier,
            score=score,
            note=str(data.get("note", "")),
        )


@dataclass
class Rubric:
    entries: list[RubricEntry] = field(default_factory=list)
    default_score: float = 0.25
    illegal_score: float = 0.0
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "entries": [e.to_dict() for e in self.entries],
            "default_score": self.default_score,
            "illegal_score": self.illegal_score,
        }
        if self.notes:
            out["notes"] = self.notes
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Rubric":
        return cls(
            entries=[RubricEntry.from_dict(e) for e in data.get("entries", [])],
            default_score=float(data.get("default_score", 0.25)),
            illegal_score=float(data.get("illegal_score", 0.0)),
            notes=str(data.get("notes", "")),
        )


@dataclass
class ObservedAction:
    tool: str
    arguments: dict[str, Any]
    canonical: str
    rationale: str = ""
    model: str | None = None
    harness: str | None = None
    agent_name: str | None = None
    source_archive: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tool": self.tool,
            "arguments": self.arguments,
            "canonical": self.canonical,
        }
        if self.rationale:
            out["rationale"] = self.rationale
        if self.model:
            out["model"] = self.model
        if self.harness:
            out["harness"] = self.harness
        if self.agent_name:
            out["agent_name"] = self.agent_name
        if self.source_archive:
            out["source_archive"] = self.source_archive
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ObservedAction":
        return cls(
            tool=str(data["tool"]),
            arguments=dict(data.get("arguments") or {}),
            canonical=str(data.get("canonical", "")),
            rationale=str(data.get("rationale", "")),
            model=data.get("model"),
            harness=data.get("harness"),
            agent_name=data.get("agent_name"),
            source_archive=data.get("source_archive"),
        )


@dataclass
class DecisionCase:
    id: str
    title: str
    domain: str
    created_at: str
    system: str
    messages: list[Message]
    target: dict[str, Any]
    rubric: Rubric
    schema: str = CASE_SCHEMA_VERSION
    tags: list[str] = field(default_factory=list)
    system_refs: list[FileRef] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    observed: ObservedAction | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def case_meta_dict(self) -> dict[str, Any]:
        """Human-readable case metadata & rubric (`case.json`)."""
        out: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "title": self.title,
            "domain": self.domain,
            "created_at": self.created_at,
            "tags": list(self.tags),
            "target": self.target,
            "rubric": self.rubric.to_dict(),
            "metadata": self.metadata,
        }
        if self.observed is not None:
            out["observed"] = self.observed.to_dict()
        return out

    def context_dict(self) -> dict[str, Any]:
        """Exact captured prefix and structured state (`context.json`)."""
        return {
            "schema": self.schema,
            "system": self.system,
            "system_refs": [r.to_dict() for r in self.system_refs],
            "messages": [m.to_dict() for m in self.messages],
            "state": self.state,
        }

    @classmethod
    def from_parts(cls, meta: dict[str, Any], ctx: dict[str, Any]) -> "DecisionCase":
        obs = meta.get("observed")
        return cls(
            schema=str(meta.get("schema", CASE_SCHEMA_VERSION)),
            id=str(meta["id"]),
            title=str(meta["title"]),
            domain=str(meta["domain"]),
            created_at=str(meta.get("created_at", "")),
            tags=list(meta.get("tags", [])),
            system=str(ctx.get("system", "")),
            system_refs=[FileRef.from_dict(r) for r in ctx.get("system_refs", [])],
            messages=[Message.from_dict(m) for m in ctx.get("messages", [])],
            target=dict(meta.get("target") or {}),
            state=dict(ctx.get("state") or {}),
            observed=ObservedAction.from_dict(obs) if obs else None,
            rubric=Rubric.from_dict(meta.get("rubric") or {}),
            metadata=dict(meta.get("metadata") or {}),
        )


def save_case(case: DecisionCase, case_dir: Path) -> None:
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "case.json").write_text(
        json.dumps(case.case_meta_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (case_dir / "context.json").write_text(
        json.dumps(case.context_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def load_case(case_dir: Path) -> DecisionCase:
    meta = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    ctx = json.loads((case_dir / "context.json").read_text(encoding="utf-8"))
    return DecisionCase.from_parts(meta, ctx)


def validate_case(case: DecisionCase, expected_id: str | None = None) -> list[str]:
    errs: list[str] = []
    if case.schema != CASE_SCHEMA_VERSION:
        errs.append(f"unexpected schema {case.schema!r} (expected {CASE_SCHEMA_VERSION!r})")
    if not case.id:
        errs.append("case id is empty")
    if expected_id and case.id != expected_id:
        errs.append(f"case id {case.id!r} != directory name {expected_id!r}")
    if not case.title:
        errs.append("case title is empty")
    if not case.domain:
        errs.append("case domain is empty")
    if not case.messages:
        errs.append("context has no messages")
    for idx, msg in enumerate(case.messages):
        if msg.role not in VALID_ROLES:
            errs.append(f"message[{idx}] has invalid role {msg.role!r}")
    if case.messages and case.messages[-1].role == "assistant":
        errs.append("last prefix message must be user or tool, not assistant")
    if not case.rubric.entries:
        errs.append("rubric has no entries")
    seen_patterns: set[str] = set()
    for idx, entry in enumerate(case.rubric.entries):
        if not entry.match:
            errs.append(f"rubric.entries[{idx}] has empty match list")
        if not (0.0 <= entry.score <= 1.0):
            errs.append(f"rubric.entries[{idx}] score {entry.score} outside [0, 1]")
        for pat in entry.match:
            key = pat.strip().lower()
            if key in seen_patterns:
                errs.append(f"duplicate rubric match pattern {pat!r}")
            seen_patterns.add(key)
    return errs
