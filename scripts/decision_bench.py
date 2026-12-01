#!/usr/bin/env python3
"""CLI for decision-point trajectory-forking benchmarks.

Subcommands:
  inspect ARCHIVE                   list all decisions in a dominion-server archive
  capture ARCHIVE --decision SEL --id ID [rubric flags...]
                                    capture a decision point into decisions/<ID>/
  list                              list captured decision cases
  show CASE [patch flags...]        inspect a case (or preview a counterfactual diff)
  check [CASE...]                   validate decision cases in decisions/
  run [CASE...] --backend BACKEND [flags...]
                                    replay cases and grade action distributions
  compare REPORT_A REPORT_B         side-by-side A/B comparison of two run reports
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from decision_bench.dominion import (  # noqa: E402
    STEP_OUTPUT_SCHEMA,
    STEP_TOOL_DESCRIPTION,
    STEP_TOOL_NAME,
    extract_case,
    list_decisions,
    normalize_action,
    patch_playbook,
    render_clean_state_prompt,
    replay_instruction_for,
    strip_analyst_notes,
)
from decision_bench.grading import (  # noqa: E402
    TrialResult,
    build_run_report,
    compare_reports,
    format_report_markdown,
    grade_action,
    load_report,
    save_report,
)
from decision_bench.ir import (  # noqa: E402
    DecisionCase,
    load_case,
    save_case,
    validate_case,
)
from decision_bench.providers import BACKENDS, BackendRequest, get_backend  # noqa: E402
from decision_bench.transforms import (  # noqa: E402
    replace_text,
    strip_assistant_prose,
    strip_thinking,
    unified_system_diff,
)

DECISIONS_DIR = ROOT / "decisions"
DEFAULT_PLAYBOOK = Path(
    os.environ.get("DOMINION_PLAYBOOK", Path.home() / "projects/dominion-playbook")
)


def _resolve_case_dirs(selectors: list[str]) -> list[Path]:
    if not selectors:
        if not DECISIONS_DIR.exists():
            return []
        return sorted(p for p in DECISIONS_DIR.iterdir() if p.is_dir() and (p / "case.json").exists())
    out: list[Path] = []
    for sel in selectors:
        p = Path(sel)
        if p.is_dir() and (p / "case.json").exists():
            out.append(p)
        elif (DECISIONS_DIR / sel / "case.json").exists():
            out.append(DECISIONS_DIR / sel)
        else:
            raise FileNotFoundError(f"decision case not found: {sel}")
    return out


def _apply_transforms(
    case: DecisionCase,
    args: argparse.Namespace,
) -> tuple[DecisionCase, list[str]]:
    patched = case
    notes: list[str] = []
    if getattr(args, "playbook", None) or getattr(args, "playbook_rev", None):
        pb_root = Path(args.playbook) if args.playbook else DEFAULT_PLAYBOOK
        patched, applied = patch_playbook(patched, pb_root, rev=args.playbook_rev)
        notes.extend(applied)
    if getattr(args, "strip_thinking", False):
        patched = strip_thinking(patched)
        notes.append("strip_thinking")
    if getattr(args, "strip_prose", False):
        patched = strip_assistant_prose(patched)
        notes.append("strip_assistant_prose")
    if getattr(args, "strip_analyst", False):
        patched, removed = strip_analyst_notes(patched)
        notes.append(f"strip_analyst({removed} lines)")
    for pair in getattr(args, "replace", None) or []:
        if "=>" not in pair:
            raise ValueError(f"--replace expects 'OLD=>NEW', got {pair!r}")
        old, new = pair.split("=>", 1)
        patched, count = replace_text(patched, old, new)
        notes.append(f"replace({count}x)")
    return patched, notes


def cmd_inspect(args: argparse.Namespace) -> int:
    decisions = list_decisions(Path(args.archive))
    if not decisions:
        print("No decisions found in archive.")
        return 1
    print(f"{'#':>3}  {'Turn':>4}  {'Decision ID':<42}  {'Chosen':<26}  Why")
    print("-" * 110)
    for d in decisions:
        turn = f"T{d.turn}" if d.turn is not None else "?"
        why = d.why.replace("\n", " ")
        if len(why) > 55:
            why = why[:52] + "..."
        print(f"{d.seq_index:>3}  {turn:>4}  {d.decision_id:<42}  {d.chosen:<26}  {why}")
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    case = extract_case(
        Path(args.archive),
        args.decision,
        args.id,
        title=args.title,
        tags=args.tag or [],
        best=args.best or [],
        acceptable=args.acceptable or [],
        blunder=args.blunder or [],
        rubric_notes=args.notes or "",
    )
    out_dir = Path(args.out) if args.out else (DECISIONS_DIR / case.id)
    save_case(case, out_dir)
    errs = validate_case(case, expected_id=out_dir.name)
    print(f"Captured {case.id} -> {out_dir}")
    print(
        f"  observed: {case.observed.canonical if case.observed else '?'} "
        f"({case.observed.model if case.observed else '?'})"
    )
    print(
        f"  prefix: {len(case.messages)} messages, system={len(case.system)} chars, "
        f"system_refs={len(case.system_refs)}, options={len(case.target.get('options') or [])}"
    )
    if errs:
        for e in errs:
            print(f"  WARNING: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    dirs = _resolve_case_dirs([])
    if not dirs:
        print("No decision cases in decisions/.")
        return 0
    for d in dirs:
        c = load_case(d)
        obs = c.observed.canonical if c.observed else "-"
        tags = ", ".join(c.tags) if c.tags else "-"
        print(f"{c.id:<44}  observed={obs:<24}  tags=[{tags}]  {c.title}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    dirs = _resolve_case_dirs([args.case])
    orig = load_case(dirs[0])
    patched, notes = _apply_transforms(orig, args)

    print(f"Case:     {orig.id} ({orig.domain})")
    print(f"Title:    {orig.title}")
    if orig.observed:
        print(
            f"Observed: {orig.observed.canonical} "
            f"(model={orig.observed.model}, harness={orig.observed.harness})"
        )
        if orig.observed.rationale:
            print(f"Why:      {orig.observed.rationale}")
    print(
        f"Context:  system={len(patched.system)} chars, messages={len(patched.messages)}, "
        f"system_refs={[r.path for r in patched.system_refs]}"
    )
    if notes:
        print(f"Patches:  {', '.join(notes)}")
    print("\nRubric:")
    for e in orig.rubric.entries:
        print(f"  [{e.tier:10s} {e.score:.2f}] {', '.join(e.match)}" + (f" — {e.note}" if e.note else ""))
    print("\nLegal options:")
    for opt in orig.target.get("options") or []:
        lbl = opt.get("label") or opt.get("card") or ""
        print(f"  {opt.get('index'):>2}: {lbl}")

    if args.diff:
        diff = unified_system_diff(orig, patched)
        print("\nSystem diff:")
        print(diff or "(no system changes)")

    if args.mode == "clean":
        print("\nClean-state prompt preview (first 1200 chars):")
        print(render_clean_state_prompt(patched, include_analyst=not args.strip_analyst)[:1200])
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    dirs = _resolve_case_dirs(args.cases)
    if not dirs:
        print("0 decision cases checked.")
        return 0
    bad = 0
    for d in dirs:
        try:
            case = load_case(d)
        except Exception as e:
            print(f"FAIL {d.name}: {e}", file=sys.stderr)
            bad += 1
            continue
        errs = validate_case(case, expected_id=d.name)
        if errs:
            for err in errs:
                print(f"FAIL {d.name}: {err}", file=sys.stderr)
            bad += 1
    if bad:
        print(f"{bad}/{len(dirs)} decision cases failed validation.", file=sys.stderr)
        return 1
    print(f"OK: {len(dirs)} decision case(s) valid.")
    return 0


def _run_one_trial(
    backend_name: str,
    case: DecisionCase,
    *,
    sample_index: int,
    mode: str,
    model: str | None,
    effort: str | None,
    include_analyst: bool,
    include_thinking: bool,
    timeout_s: int,
    auth_dir: str | None = None,
) -> TrialResult:
    backend = get_backend(backend_name)
    clean_prompt = (
        render_clean_state_prompt(case, include_analyst=include_analyst)
        if mode == "clean"
        else None
    )
    req = BackendRequest(
        case=case,
        mode=mode,
        tool_name=STEP_TOOL_NAME,
        tool_description=STEP_TOOL_DESCRIPTION,
        output_schema=STEP_OUTPUT_SCHEMA,
        replay_instruction=replay_instruction_for(case),
        clean_prompt=clean_prompt,
        model=model,
        effort=effort,
        timeout_s=timeout_s,
        include_thinking_in_transcript=include_thinking,
        auth_dir=auth_dir,
    )
    resp = backend.run(req)
    if resp.error and resp.parsed is None:
        return TrialResult(
            case_id=case.id,
            sample_index=sample_index,
            backend=backend_name,
            model=model,
            effort=effort,
            mode=mode,
            canonical_action="",
            legal=False,
            tier="error" if resp.error != "dry-run" else "dry-run",
            score=0.0,
            raw_output=resp.raw_text,
            thinking=resp.thinking,
            error=resp.error,
            duration_s=resp.duration_s,
            usage=resp.usage,
        )

    canonical, legal, norm_err = normalize_action(resp.parsed, case.target)
    tier, score = grade_action(canonical, legal, case.rubric)
    rationale = str((resp.parsed or {}).get("why") or "")
    return TrialResult(
        case_id=case.id,
        sample_index=sample_index,
        backend=backend_name,
        model=model,
        effort=effort,
        mode=mode,
        canonical_action=canonical,
        legal=legal,
        tier=tier,
        score=score,
        rationale=rationale,
        parsed_arguments=resp.parsed,
        raw_output=resp.raw_text,
        thinking=resp.thinking,
        error=norm_err or resp.error,
        duration_s=resp.duration_s,
        usage=resp.usage,
    )


def cmd_run(args: argparse.Namespace) -> int:
    dirs = _resolve_case_dirs(args.cases)
    if not dirs:
        print("No decision cases found to run.", file=sys.stderr)
        return 1

    cases: list[DecisionCase] = []
    all_patches: list[str] = []
    for d in dirs:
        orig = load_case(d)
        patched, notes = _apply_transforms(orig, args)
        cases.append(patched)
        for n in notes:
            if n not in all_patches:
                all_patches.append(n)

    tasks: list[tuple[DecisionCase, int]] = []
    for case in cases:
        for s in range(args.samples):
            tasks.append((case, s))

    trials_by_case: dict[str, list[TrialResult]] = {c.id: [] for c in cases}

    def execute(item: tuple[DecisionCase, int]) -> TrialResult:
        case, s_idx = item
        return _run_one_trial(
            args.backend,
            case,
            sample_index=s_idx,
            mode=args.mode,
            model=args.model,
            effort=args.effort,
            include_analyst=not args.strip_analyst,
            include_thinking=not args.strip_thinking,
            timeout_s=args.timeout,
            auth_dir=args.auth_dir,
        )

    workers = max(1, min(args.concurrency, len(tasks)))
    if workers == 1:
        for item in tasks:
            tr = execute(item)
            trials_by_case[tr.case_id].append(tr)
            if not args.quiet:
                print(
                    f"[{tr.case_id} #{tr.sample_index+1}/{args.samples}] "
                    f"{tr.canonical_action or '<err>'} -> {tr.tier} ({tr.score:.2f}) "
                    f"[{tr.duration_s:.1f}s]"
                    + (f" — {tr.rationale[:100]}" if tr.rationale else "")
                    + (f" ERR={tr.error}" if tr.error else ""),
                    file=sys.stderr,
                )
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(execute, item) for item in tasks]
            for fut in concurrent.futures.as_completed(futs):
                tr = fut.result()
                trials_by_case[tr.case_id].append(tr)
                if not args.quiet:
                    print(
                        f"[{tr.case_id} #{tr.sample_index+1}/{args.samples}] "
                        f"{tr.canonical_action or '<err>'} -> {tr.tier} ({tr.score:.2f}) "
                        f"[{tr.duration_s:.1f}s]"
                        + (f" — {tr.rationale[:100]}" if tr.rationale else "")
                        + (f" ERR={tr.error}" if tr.error else ""),
                        file=sys.stderr,
                    )

    for cid in trials_by_case:
        trials_by_case[cid].sort(key=lambda t: t.sample_index)

    label = args.label or (
        f"{args.backend}/{args.model or 'default'}-{args.mode}"
        + (f"@{args.playbook_rev}" if args.playbook_rev else "")
    )
    report = build_run_report(
        label=label,
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        config={
            "backend": args.backend,
            "model": args.model,
            "effort": args.effort,
            "mode": args.mode,
            "samples": args.samples,
            "playbook": str(args.playbook or (DEFAULT_PLAYBOOK if args.playbook_rev else "")) or None,
            "playbook_rev": args.playbook_rev,
            "patches": all_patches,
        },
        cases=cases,
        trials_by_case=trials_by_case,
    )
    print(format_report_markdown(report))
    if args.out:
        out_path = Path(args.out)
        save_report(report, out_path)
        print(f"\nSaved report -> {out_path}", file=sys.stderr)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    ra = load_report(Path(args.report_a))
    rb = load_report(Path(args.report_b))
    print(compare_reports(ra, rb))
    return 0


def _add_transform_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--playbook",
        help="Path to dominion-playbook repo for counterfactual file patching",
    )
    parser.add_argument(
        "--playbook-rev",
        help="Git revision inside --playbook (defaults to ~/projects/dominion-playbook)",
    )
    parser.add_argument(
        "--strip-thinking",
        action="store_true",
        help="Remove prior assistant thinking/reasoning from the prefix",
    )
    parser.add_argument(
        "--strip-prose",
        action="store_true",
        help="Remove prior assistant prose (keeping tool calls)",
    )
    parser.add_argument(
        "--strip-analyst",
        action="store_true",
        help="Remove injected analyst notes from the prefix/state",
    )
    parser.add_argument(
        "--replace",
        action="append",
        help="Literal text patch 'OLD=>NEW' across system and messages (repeatable)",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Decision-point counterfactual benchmark runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("inspect", help="List decisions in a dominion-server archive")
    sp.add_argument("archive", help="Path to archive directory or interactions.jsonl")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("capture", help="Capture a decision point into decisions/<id>/")
    sp.add_argument("archive", help="Path to archive directory or interactions.jsonl")
    sp.add_argument("--decision", required=True, help="Decision ID, #N (1-based), or substring")
    sp.add_argument("--id", required=True, help="Case ID (directory name under decisions/)")
    sp.add_argument("--title", help="Human-readable case title")
    sp.add_argument("--tag", action="append", help="Case tag (repeatable)")
    sp.add_argument("--best", action="append", help="Best canonical action (repeatable)")
    sp.add_argument("--acceptable", action="append", help="Acceptable action (repeatable)")
    sp.add_argument("--blunder", action="append", help="Blunder action (repeatable)")
    sp.add_argument("--notes", help="Rubric notes explaining the position")
    sp.add_argument("--out", help="Override output directory")
    sp.set_defaults(func=cmd_capture)

    sp = sub.add_parser("list", help="List captured decision cases")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("show", help="Inspect a captured case and optional patch diff")
    sp.add_argument("case", help="Case ID or path")
    sp.add_argument("--mode", choices=["exact", "clean"], default="exact")
    sp.add_argument("--diff", action="store_true", help="Show unified diff of system prompt patch")
    _add_transform_flags(sp)
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("check", help="Validate captured decision cases")
    sp.add_argument("cases", nargs="*", help="Specific case IDs (default: all)")
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser("run", help="Replay decision cases and grade action distributions")
    sp.add_argument("cases", nargs="*", help="Specific case IDs or paths (default: all)")
    sp.add_argument("--backend", choices=sorted(BACKENDS), default="dry-run")
    sp.add_argument("--model", help="Model ID for the backend")
    sp.add_argument("--effort", help="Reasoning effort (if supported by backend)")
    sp.add_argument("--mode", choices=["exact", "clean"], default="exact")
    sp.add_argument("--samples", type=int, default=1, help="Samples per case (default: 1)")
    sp.add_argument("--concurrency", type=int, default=1, help="Parallel trial workers")
    sp.add_argument("--timeout", type=int, default=180, help="Per-trial timeout in seconds")
    sp.add_argument("--auth-dir", help="Optional auth/home directory for CLI backends (e.g. agy GEMINI_HOME)")
    sp.add_argument("--label", help="Label for this run in reports and A/B comparisons")
    sp.add_argument("--out", help="Write full JSON report to this path")
    sp.add_argument("--quiet", action="store_true", help="Suppress per-trial stderr progress")
    _add_transform_flags(sp)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("compare", help="Compare two JSON run reports side-by-side")
    sp.add_argument("report_a", help="Baseline report JSON")
    sp.add_argument("report_b", help="Candidate report JSON")
    sp.set_defaults(func=cmd_compare)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
