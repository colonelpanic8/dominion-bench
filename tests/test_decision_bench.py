"""Unit tests for the `decision_bench` framework (stdlib unittest)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from decision_bench.dominion import (  # noqa: E402
    extract_case,
    list_decisions,
    normalize_action,
    patch_playbook,
    render_clean_state_prompt,
    strip_analyst_notes,
)
from decision_bench.grading import (  # noqa: E402
    TrialResult,
    build_run_report,
    compare_reports,
    format_report_markdown,
    grade_action,
)
from decision_bench.ir import (  # noqa: E402
    DecisionCase,
    FileRef,
    Message,
    Rubric,
    RubricEntry,
    ToolCall,
    ToolResult,
    load_case,
    save_case,
    validate_case,
)
from decision_bench.providers import DryRunBackend, extract_json_object  # noqa: E402
from decision_bench.transforms import (  # noqa: E402
    patch_case_files,
    render_transcript_prompt,
    replace_markdown_section,
    replace_text,
    strip_assistant_prose,
    strip_thinking,
    unified_system_diff,
)


def _sample_view(decision_id: str, turn: int = 4) -> dict:
    return {
        "game": {
            "id": "g1",
            "kingdom": ["Torturer", "Worker's Village", "Farrier"],
            "landscapes": ["Hasty"],
            "running": True,
        },
        "turn": {
            "number": turn,
            "yourTurn": True,
            "activePlayer": "P2",
            "actions": 3,
            "buys": 2,
            "coins": 6,
            "debt": 0,
        },
        "you": {
            "name": "P2",
            "vp": 2,
            "hand": {"count": 2, "known": {"Estate": 2}, "unknown": 0},
            "inPlay": {"count": 8, "known": {"Copper": 6, "Worker's Village": 2}, "unknown": 0},
            "deck": {"count": 1, "known": {"Copper": 1}, "unknown": 0},
            "discard": {"count": 0, "known": {}, "unknown": 0},
            "owned": {"known": {"Copper": 7, "Estate": 2, "Worker's Village": 2}, "unknown": 0},
        },
        "opponents": [
            {
                "name": "P1",
                "vp": 2,
                "hand": {"count": 5, "known": {}, "unknown": 5},
                "inPlay": {"count": 0, "known": {}, "unknown": 0},
                "deck": {"count": 5, "known": {}, "unknown": 5},
                "discard": {"count": 0, "known": {}, "unknown": 0},
                "owned": {"known": {"Copper": 7, "Estate": 2, "Worker's Village": 1}, "unknown": 0},
            }
        ],
        "supply": [
            {"card": "Torturer", "cost": {"coins": 5}, "count": 10, "tokens": {"debt": 1}},
            {"card": "Worker's Village", "cost": {"coins": 4}, "count": 6, "tokens": {}},
            {"card": "Farrier", "cost": {"coins": 2}, "count": 10, "tokens": {}},
        ],
        "landscapes": [{"card": "Hasty", "kind": "trait"}],
        "lasting": [],
        "trash": {"count": 2, "known": {"Estate": 2}, "unknown": 0},
        "sinceLastDecision": [
            {"seq": 1, "text": "P2 plays 6 Copper. (+$6)", "type": "play"},
        ],
        "decision": {
            "id": decision_id,
            "prompt": "You may buy cards",
            "kind": "cards",
            "min": 0,
            "max": 1,
            "ordered": False,
            "nameAny": False,
            "options": [
                {"index": 0, "label": "Buy Torturer"},
                {"index": 1, "label": "Buy Worker's Village"},
                {"index": 2, "label": "Buy Farrier"},
                {"index": 3, "label": "End Buys"},
            ],
        },
    }


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class TestTransformsAndIR(unittest.TestCase):
    def test_replace_markdown_section_preserves_stop_marker(self) -> None:
        sys_text = (
            "Intro brief.\n\n"
            "# Decisions at the table\n\n"
            "**Old rule.** Always contest.\n\n"
            "Your game tools are named mcp_dominion_step."
        )
        new_doc = "# Decisions at the table\n\n**New rule.** Weigh deck needs.\n"
        updated, ok = replace_markdown_section(
            sys_text,
            "# Decisions at the table",
            new_doc,
            stop_markers=["Your game tools are named"],
        )
        self.assertTrue(ok)
        self.assertIn("Intro brief.", updated)
        self.assertIn("**New rule.** Weigh deck needs.", updated)
        self.assertNotIn("**Old rule.**", updated)
        self.assertTrue(updated.endswith("Your game tools are named mcp_dominion_step."))

    def test_patch_case_files_supports_working_tree_and_git_rev(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "pb"
            (repo / "skills/play-game/references").mkdir(parents=True)
            (repo / "context").mkdir(parents=True)
            live = repo / "skills/play-game/references/live-decisions.md"
            strat = repo / "context/strategy.md"

            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)

            live.write_text("# Decisions at the table\n\nVersion 1.\n", encoding="utf-8")
            strat.write_text("# Strategy v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "v1"], check=True, capture_output=True)
            rev1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            live.write_text("# Decisions at the table\n\nVersion 2.\n", encoding="utf-8")
            strat.write_text("# Strategy v2\n", encoding="utf-8")

            case = DecisionCase(
                id="c1",
                title="t",
                domain="dominion",
                created_at="2026-12-01T00:00:00Z",
                system="Prefix\n\n# Decisions at the table\n\nOrig.\nYour game tools are named x.",
                system_refs=[
                    FileRef(
                        repo="playbook",
                        path="skills/play-game/references/live-decisions.md",
                        section="# Decisions at the table",
                        stop_markers=["Your game tools are named"],
                    )
                ],
                messages=[
                    Message(
                        role="user",
                        content="Play Dominion.\n\n# Decisions at the table\n\nOrig.\nYour game tools are named x.",
                    ),
                    Message(
                        role="assistant",
                        thinking="secret thought",
                        content="Let me read strategy.",
                        tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "context/strategy.md"})],
                    ),
                    Message(
                        role="tool",
                        tool_results=[
                            ToolResult(
                                call_id="c1",
                                name="read_file",
                                content="# Strategy orig\n",
                                file_ref=FileRef(repo="playbook", path="context/strategy.md"),
                            )
                        ],
                    ),
                ],
                target={"decision_id": "d1", "min": 1, "max": 1, "options": [{"index": 0, "label": "Buy Torturer"}]},
                rubric=Rubric(entries=[RubricEntry(match=["Buy Torturer"], tier="best", score=1.0)]),
            )

            p_v1, notes_v1 = patch_case_files(case, "playbook", repo, rev=rev1)
            self.assertEqual(len(notes_v1), 3)
            self.assertIn("Version 1.", p_v1.system)
            self.assertIn("Version 1.", p_v1.messages[0].content)
            self.assertNotIn("Orig.", p_v1.messages[0].content)
            self.assertEqual(p_v1.messages[2].tool_results[0].content, "# Strategy v1\n")

            p_wt, _ = patch_case_files(case, "playbook", repo, rev=None)
            self.assertIn("Version 2.", p_wt.system)
            self.assertEqual(p_wt.messages[2].tool_results[0].content, "# Strategy v2\n")
            self.assertIn("-Orig.", unified_system_diff(case, p_wt))

            no_think = strip_thinking(case)
            self.assertIsNone(no_think.messages[1].thinking)
            no_prose = strip_assistant_prose(case)
            self.assertEqual(no_prose.messages[1].content, "")
            rep, cnt = replace_text(case, "Orig.", "Replaced.")
            self.assertEqual(cnt, 2)
            self.assertIn("Replaced.", rep.system)

    def test_save_load_and_validate(self) -> None:
        case = DecisionCase(
            id="demo-case",
            title="Demo",
            domain="dominion",
            created_at="2026-12-01T00:00:00Z",
            system="sys",
            messages=[Message(role="user", content="hi")],
            target={"decision_id": "d1", "min": 1, "max": 1, "options": [{"index": 0, "label": "Buy Silver"}]},
            rubric=Rubric(entries=[RubricEntry(match=["Buy Silver"], tier="best", score=1.0)]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "demo-case"
            save_case(case, cdir)
            loaded = load_case(cdir)
            self.assertEqual(loaded.id, "demo-case")
            self.assertEqual(validate_case(loaded, expected_id="demo-case"), [])


class TestDominionExtractors(unittest.TestCase):
    def test_extract_antigravity_archive(self) -> None:
        v = _sample_view("d_t4")
        recs = [
            {"kind": "setup", "data": {"agent": "Neon", "model": "gemini-4-neon-high", "program": "Antigravity", "playbook": {"digest": "abc"}}},
            {"kind": "seat", "data": {"agent": {"program": "antigravity", "model": "gemini-4-neon-high"}, "job": {"game_id": "g1"}}},
            {"kind": "request", "data": {"source": "dominion", "tool": "state", "arguments": {}}},
            {"kind": "response", "data": {"source": "dominion", "tool": "state", "reply": {"ok": True, "text": "INITIAL", "json": {"view": v, "glossary": [{"name": "Torturer", "cost": {"coins": 5}, "types": ["Action", "Attack"], "text": "+3 Cards."}]}}}},
            {"kind": "native_request", "data": {"program": "antigravity", "system": "Brief.\n\n# Decisions at the table\n\nOld text.\nYour game tools are named mcp_dominion_step.", "prompt": "Initial prompt\n\n| Card | Rating |\n| --- | ---: |\n| Torturer | 5.0 |"}},
            {"kind": "request", "data": {"source": "dominion", "tool": "wait", "arguments": {}}},
            {"kind": "response", "data": {"source": "dominion", "tool": "wait", "reply": {"ok": True, "text": "Opening analyst (initial kingdom): Torturer is key.\nDECISION d_t4", "json": {"view": v}}}},
            {"kind": "request", "data": {"source": "dominion", "tool": "step", "arguments": {"decision": "d_t4", "indices": [1], "expect": ["Buy Worker's Village"], "why": "Contest WV"}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_jsonl(Path(tmp) / "interactions.jsonl", recs)
            decs = list_decisions(p)
            self.assertEqual(len(decs), 1)
            self.assertEqual(decs[0].chosen, "Buy Worker's Village")

            case = extract_case(p, "#1", "agy-test", best=["Buy Torturer"], blunder=["Buy Worker's Village"])
            self.assertEqual(validate_case(case, expected_id="agy-test"), [])
            self.assertEqual(len(case.system_refs), 1)
            self.assertEqual(case.observed.canonical, "Buy Worker's Village")
            self.assertEqual(case.messages[-1].role, "tool")
            self.assertIn("Opening analyst", case.messages[-1].tool_results[0].content)

            stripped, removed = strip_analyst_notes(case)
            self.assertEqual(removed, 1)
            self.assertNotIn("Opening analyst", stripped.messages[-1].tool_results[0].content)

            clean = render_clean_state_prompt(case)
            self.assertIn("Torturer", clean)
            self.assertIn("DECISION d_t4", clean)
            self.assertIn("| Torturer | 5.0 |", clean)

    def test_extract_direct_openai_archive_with_playbook_read_file(self) -> None:
        v = _sample_view("d10")
        recs = [
            {"kind": "setup", "data": {"agent": "Astra", "model": "gpt-6.2-astra", "playbook": {"digest": "def"}}},
            {"kind": "seat", "data": {"agent": {"provider": "openai", "model": "gpt-6.2-astra"}, "job": {"game_id": "g2"}}},
            {"kind": "direct_instructions", "data": {"instructions": "Direct system prompt."}},
            {"kind": "direct_input", "data": {"type": "message", "role": "user", "content": "Start game."}},
            {"kind": "native_event", "data": {"type": "item.completed", "item": {"type": "reasoning", "text": "Read strategy first."}}},
            {"kind": "native_event", "data": {"type": "item.completed", "item": {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{\"path\":\"context/strategy.md\"}"}}},
            {"kind": "request", "data": {"source": "playbook", "tool": "read_file", "arguments": {"path": "context/strategy.md"}}},
            {"kind": "response", "data": {"source": "playbook", "tool": "read_file", "reply": {"ok": True, "text": "# Old Strategy"}}},
            {"kind": "direct_input", "data": {"type": "function_call_output", "call_id": "c1", "output": "# Old Strategy"}},
            {"kind": "native_event", "data": {"type": "item.completed", "item": {"type": "function_call", "call_id": "c2", "name": "state", "arguments": "{}"}}},
            {"kind": "request", "data": {"source": "dominion", "tool": "state", "arguments": {}}},
            {"kind": "response", "data": {"source": "dominion", "tool": "state", "reply": {"ok": True, "text": "STATE VIEW", "json": {"view": v}}}},
            {"kind": "direct_input", "data": {"type": "function_call_output", "call_id": "c2", "output": "STATE VIEW"}},
            {"kind": "native_event", "data": {"type": "item.completed", "item": {"type": "function_call", "call_id": "c3", "name": "step", "arguments": "{\"decision\":\"d10\",\"indices\":[0],\"expect\":[\"Buy Torturer\"]}"}}},
            {"kind": "request", "data": {"source": "dominion", "tool": "step", "arguments": {"decision": "d10", "indices": [0], "expect": ["Buy Torturer"], "why": "Need draw"}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_jsonl(Path(tmp) / "interactions.jsonl", recs)
            case = extract_case(p, "d10", "direct-test", best=["Buy Torturer"])
            self.assertEqual(validate_case(case, expected_id="direct-test"), [])
            # Ensure target call c3 was NOT leaked into prefix messages
            all_call_ids = [tc.id for m in case.messages for tc in m.tool_calls]
            self.assertEqual(all_call_ids, ["c1", "c2"])
            # Ensure read_file result got tagged with FileRef
            frefs = [tr.file_ref for m in case.messages for tr in m.tool_results if tr.file_ref]
            self.assertEqual(len(frefs), 1)
            self.assertEqual(frefs[0].path, "context/strategy.md")

    def test_clean_state_prompt_renders_tokens_and_other_zones(self) -> None:
        v = _sample_view("d_tokens")
        v["you"]["tokens"] = {"coffers": 6}
        v["you"]["otherZones"] = {"tavern": {"count": 2, "known": {"Distant Lands": 2}, "unknown": 0}}
        v["opponents"][0]["tokens"] = {"coffers": 2}
        v["opponents"][0]["otherZones"] = {"exile": {"count": 1, "known": {"Province": 1}, "unknown": 0}}
        case = DecisionCase(
            id="tokens-test",
            title="Tokens test",
            domain="dominion",
            created_at="2026-12-01T00:00:00Z",
            system="sys",
            messages=[Message(role="user", content="hi")],
            state={"view": v},
            target=v["decision"],
            rubric=Rubric(entries=[RubricEntry(match=["Buy Torturer"], tier="best", score=1.0)]),
        )
        clean = render_clean_state_prompt(case)
        self.assertIn('tokens: {"coffers": 6}', clean)
        self.assertIn("tavern: 2 (2 Distant Lands)", clean)
        self.assertIn('tokens: {"coffers": 2}', clean)
        self.assertIn("exile: 1 (Province)", clean)


class TestGradingAndProviders(unittest.TestCase):
    def test_normalize_action_and_grading(self) -> None:
        target = _sample_view("d1")["decision"]
        canon, ok, err = normalize_action(
            {"decision": "d1", "indices": [0], "expect": ["Buy Torturer"], "why": "draw"},
            target,
        )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(canon, "Buy Torturer")

        # Expect mismatch rejected
        _, ok_bad, err_bad = normalize_action(
            {"decision": "d1", "indices": [0], "expect": ["Buy Worker's Village"]},
            target,
        )
        self.assertFalse(ok_bad)
        self.assertIn("expect", err_bad or "")

        rubric = Rubric(
            entries=[
                RubricEntry(match=["Buy Torturer"], tier="best", score=1.0),
                RubricEntry(match=["Buy Worker's Village"], tier="blunder", score=0.0),
            ]
        )
        self.assertEqual(grade_action("Buy Torturer", True, rubric), ("best", 1.0))
        self.assertEqual(grade_action("Buy Worker's Village", True, rubric), ("blunder", 0.0))
        self.assertEqual(grade_action("Buy Farrier", True, rubric), ("other", 0.25))
        self.assertEqual(grade_action("Buy Torturer", False, rubric), ("illegal", 0.0))

    def test_extract_json_object(self) -> None:
        self.assertEqual(extract_json_object('{"indices": [0]}'), {"indices": [0]})
        self.assertEqual(
            extract_json_object('Sure!\n```json\n{"indices": [8], "why": "draw"}\n```'),
            {"indices": [8], "why": "draw"},
        )
        self.assertEqual(
            extract_json_object('Thinking... {"decision": "d1", "indices": [0]} done.'),
            {"decision": "d1", "indices": [0]},
        )

    def test_report_and_ab_comparison(self) -> None:
        case = DecisionCase(
            id="c1",
            title="Test",
            domain="dominion",
            created_at="2026-12-01T00:00:00Z",
            system="s",
            messages=[Message(role="user", content="u")],
            target={},
            rubric=Rubric(entries=[RubricEntry(match=["Buy Torturer"], tier="best", score=1.0)]),
        )
        t_a = [
            TrialResult("c1", 0, "agy", "neon", None, "exact", "Buy Worker's Village", True, "blunder", 0.0),
            TrialResult("c1", 1, "agy", "neon", None, "exact", "Buy Torturer", True, "best", 1.0),
        ]
        t_b = [
            TrialResult("c1", 0, "agy", "neon", None, "exact", "Buy Torturer", True, "best", 1.0),
            TrialResult("c1", 1, "agy", "neon", None, "exact", "Buy Torturer", True, "best", 1.0),
        ]
        ra = build_run_report(label="old", created_at="now", config={"backend": "agy", "mode": "exact"}, cases=[case], trials_by_case={"c1": t_a})
        rb = build_run_report(label="new", created_at="now", config={"backend": "agy", "mode": "exact"}, cases=[case], trials_by_case={"c1": t_b})
        md = format_report_markdown(ra)
        self.assertIn("0.50", md)
        cmp_md = compare_reports(ra, rb)
        self.assertIn("+0.50", cmp_md)
        self.assertIn("old", cmp_md)
        self.assertIn("new", cmp_md)


if __name__ == "__main__":
    unittest.main()
