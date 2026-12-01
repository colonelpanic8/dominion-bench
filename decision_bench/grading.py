"""Tiered rubric grading, multi-trial aggregation, and A/B run comparison."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ir import DecisionCase, Rubric

REPORT_SCHEMA_VERSION = "decision-bench-report@1"


@dataclass
class TrialResult:
    case_id: str
    sample_index: int
    backend: str
    model: str | None
    effort: str | None
    mode: str
    canonical_action: str
    legal: bool
    tier: str
    score: float
    rationale: str = ""
    parsed_arguments: dict[str, Any] | None = None
    raw_output: str = ""
    thinking: str | None = None
    error: str | None = None
    duration_s: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "case_id": self.case_id,
            "sample_index": self.sample_index,
            "backend": self.backend,
            "model": self.model,
            "effort": self.effort,
            "mode": self.mode,
            "canonical_action": self.canonical_action,
            "legal": self.legal,
            "tier": self.tier,
            "score": self.score,
            "rationale": self.rationale,
            "parsed_arguments": self.parsed_arguments,
            "duration_s": round(self.duration_s, 3),
        }
        if self.raw_output:
            out["raw_output"] = self.raw_output
        if self.thinking:
            out["thinking"] = self.thinking
        if self.error:
            out["error"] = self.error
        if self.usage:
            out["usage"] = self.usage
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrialResult":
        return cls(
            case_id=data["case_id"],
            sample_index=int(data["sample_index"]),
            backend=data["backend"],
            model=data.get("model"),
            effort=data.get("effort"),
            mode=data["mode"],
            canonical_action=data.get("canonical_action", ""),
            legal=bool(data.get("legal", False)),
            tier=data.get("tier", "error"),
            score=float(data.get("score", 0.0)),
            rationale=str(data.get("rationale", "")),
            parsed_arguments=data.get("parsed_arguments"),
            raw_output=str(data.get("raw_output", "")),
            thinking=data.get("thinking"),
            error=data.get("error"),
            duration_s=float(data.get("duration_s", 0.0)),
            usage=dict(data.get("usage") or {}),
        )


def _pattern_matches(pattern: str, canonical: str) -> bool:
    pat = pattern.strip()
    if pat.startswith("re:"):
        return re.search(pat[3:], canonical, re.IGNORECASE) is not None
    return pat.lower() == canonical.strip().lower()


def grade_action(canonical: str, legal: bool, rubric: Rubric) -> tuple[str, float]:
    """Grade a normalized action against a tiered `Rubric`."""
    if not legal:
        return "illegal", rubric.illegal_score
    for entry in rubric.entries:
        for pat in entry.match:
            if _pattern_matches(pat, canonical):
                return entry.tier, entry.score
    return "other", rubric.default_score


def summarize_case_trials(case: DecisionCase, trials: list[TrialResult]) -> dict[str, Any]:
    n = len(trials)
    if n == 0:
        return {
            "case_id": case.id,
            "title": case.title,
            "samples": 0,
            "mean_score": 0.0,
            "best_rate": 0.0,
            "blunder_rate": 0.0,
            "legal_rate": 0.0,
            "actions": {},
            "tiers": {},
            "avg_duration_s": 0.0,
        }
    actions = Counter(t.canonical_action or "<error>" for t in trials)
    tiers = Counter(t.tier for t in trials)
    return {
        "case_id": case.id,
        "title": case.title,
        "samples": n,
        "mean_score": round(sum(t.score for t in trials) / n, 4),
        "best_rate": round(tiers["best"] / n, 4),
        "blunder_rate": round(tiers["blunder"] / n, 4),
        "legal_rate": round(sum(1 for t in trials if t.legal) / n, 4),
        "actions": dict(actions.most_common()),
        "tiers": dict(tiers),
        "avg_duration_s": round(sum(t.duration_s for t in trials) / n, 3),
    }


def build_run_report(
    *,
    label: str,
    created_at: str,
    config: dict[str, Any],
    cases: list[DecisionCase],
    trials_by_case: dict[str, list[TrialResult]],
) -> dict[str, Any]:
    case_summaries: dict[str, Any] = {}
    all_trials: list[TrialResult] = []
    for case in cases:
        trials = trials_by_case.get(case.id, [])
        all_trials.extend(trials)
        case_summaries[case.id] = {
            "summary": summarize_case_trials(case, trials),
            "trials": [t.to_dict() for t in trials],
        }
    total = len(all_trials)
    overall = {
        "cases": len(cases),
        "trials": total,
        "mean_score": round(sum(t.score for t in all_trials) / total, 4) if total else 0.0,
        "best_rate": round(sum(1 for t in all_trials if t.tier == "best") / total, 4)
        if total
        else 0.0,
        "blunder_rate": round(sum(1 for t in all_trials if t.tier == "blunder") / total, 4)
        if total
        else 0.0,
        "legal_rate": round(sum(1 for t in all_trials if t.legal) / total, 4) if total else 0.0,
    }
    return {
        "schema": REPORT_SCHEMA_VERSION,
        "label": label,
        "created_at": created_at,
        "config": config,
        "overall": overall,
        "cases": case_summaries,
    }


def save_report(report: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _fmt_actions(actions: dict[str, int]) -> str:
    return ", ".join(f"{name} ({cnt})" for name, cnt in actions.items())


def format_report_markdown(report: dict[str, Any]) -> str:
    ov = report["overall"]
    cfg = report.get("config", {})
    lines = [
        f"# Decision Benchmark: {report.get('label', 'run')}",
        "",
        f"- Backend: `{cfg.get('backend')}` · Model: `{cfg.get('model') or 'default'}`"
        + (f" · Effort: `{cfg.get('effort')}`" if cfg.get("effort") else "")
        + f" · Mode: `{cfg.get('mode')}`",
    ]
    if cfg.get("playbook"):
        lines.append(
            f"- Playbook: `{cfg.get('playbook')}` (rev: `{cfg.get('playbook_rev') or 'working-tree'}`)"
        )
    if cfg.get("patches"):
        lines.append(f"- Patches: {', '.join(cfg['patches'])}")
    lines.extend(
        [
            f"- Overall: **{ov['mean_score']:.2f}** mean score · "
            f"**{ov['best_rate']*100:.0f}%** best · "
            f"**{ov['blunder_rate']*100:.0f}%** blunder · "
            f"**{ov['legal_rate']*100:.0f}%** legal ({ov['trials']} trials across {ov['cases']} cases)",
            "",
            "| Case | N | Score | Best | Blunder | Actions |",
            "| --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for cid, entry in report["cases"].items():
        s = entry["summary"]
        lines.append(
            f"| `{cid}` | {s['samples']} | {s['mean_score']:.2f} | "
            f"{s['best_rate']*100:.0f}% | {s['blunder_rate']*100:.0f}% | "
            f"{_fmt_actions(s['actions'])} |"
        )
    return "\n".join(lines)


def compare_reports(report_a: dict[str, Any], report_b: dict[str, Any]) -> str:
    """Render a side-by-side A/B Markdown comparison between two run reports."""
    la = report_a.get("label", "A")
    lb = report_b.get("label", "B")
    oa, ob = report_a["overall"], report_b["overall"]
    ds = ob["mean_score"] - oa["mean_score"]
    dbest = (ob["best_rate"] - oa["best_rate"]) * 100
    dblund = (ob["blunder_rate"] - oa["blunder_rate"]) * 100

    lines = [
        f"# A/B Comparison: `{la}` vs `{lb}`",
        "",
        f"- **Score:** {oa['mean_score']:.2f} → {ob['mean_score']:.2f} ({ds:+.2f})",
        f"- **Best rate:** {oa['best_rate']*100:.0f}% → {ob['best_rate']*100:.0f}% ({dbest:+.0f}pp)",
        f"- **Blunder rate:** {oa['blunder_rate']*100:.0f}% → {ob['blunder_rate']*100:.0f}% ({dblund:+.0f}pp)",
        "",
        f"| Case | {la} | {lb} | Δ Score | Actions ({la} → {lb}) |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    all_ids = sorted(set(report_a["cases"].keys()) | set(report_b["cases"].keys()))
    for cid in all_ids:
        sa = report_a["cases"].get(cid, {}).get("summary")
        sb = report_b["cases"].get(cid, {}).get("summary")
        if sa and sb:
            delta = sb["mean_score"] - sa["mean_score"]
            lines.append(
                f"| `{cid}` | {sa['mean_score']:.2f} | {sb['mean_score']:.2f} | {delta:+.2f} | "
                f"{_fmt_actions(sa['actions'])} → {_fmt_actions(sb['actions'])} |"
            )
        elif sa:
            lines.append(f"| `{cid}` | {sa['mean_score']:.2f} | — | — | {_fmt_actions(sa['actions'])} → — |")
        elif sb:
            lines.append(f"| `{cid}` | — | {sb['mean_score']:.2f} | — | — → {_fmt_actions(sb['actions'])} |")
    return "\n".join(lines)
