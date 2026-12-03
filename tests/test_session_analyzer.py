import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sidecars" / "stats"))

import session_analyzer as sa  # noqa: E402


class SessionAnalyzerTests(unittest.TestCase):
    def _write_transcript(self, tmpdir: str, events: list[dict]) -> pathlib.Path:
        p = pathlib.Path(tmpdir) / "transcript.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        return p

    def test_analyze_multi_step_session(self) -> None:
        events = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-25T10:00:00Z",
                "content": "<USER_REQUEST>Check project build</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-medium",
                "created_at": "2026-11-25T10:00:05Z",
                "input_tokens": 20000,
                "cache_read_tokens": 0,
                "output_tokens": 500,
                "tool_calls": [{"name": "read_file", "args": {"Path": "src/app.py"}}],
                "content": "Inspecting app.py",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-medium",
                "created_at": "2026-11-25T10:00:10Z",
                "input_tokens": 4000,
                "cache_read_tokens": 20000,
                "output_tokens": 800,
                "content": "Done",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            tp = self._write_transcript(td, events)
            res = sa.analyze_transcript(tp, "11111111-2222-3333-4444-555555555555")

        self.assertEqual(res["title"], "Check project build")
        self.assertEqual(res["user_turn_count"], 1)
        self.assertEqual(res["token_step_count"], 2)
        self.assertEqual(res["tool_call_count"], 1)
        self.assertEqual(res["totals"]["uncached_input_tokens"], 24000)
        self.assertEqual(res["totals"]["cached_tokens"], 20000)
        self.assertEqual(res["totals"]["output_tokens"], 1300)
        self.assertEqual(res["totals"]["peak_context"], 24000)
        self.assertGreater(res["totals"]["total_cost"], 0)
        self.assertGreater(res["totals"]["cache_saved"], 0)
        self.assertEqual(res["optimum"]["state"], "wait")
        self.assertEqual(res["optimum"]["score"], 100)
        self.assertEqual(res["tools"][0], {"name": "read_file", "count": 1})

    def test_high_context_low_cache_triggers_new_session_warning(self) -> None:
        events = [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Big task</USER_REQUEST>"}]
        for i in range(1, 16):
            events.append({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "model": "claude-opus-4",
                "input_tokens": 140000 + i * 5000,
                "cache_read_tokens": 20000,
                "output_tokens": 1200,
            })
        with tempfile.TemporaryDirectory() as td:
            tp = self._write_transcript(td, events)
            res = sa.analyze_transcript(tp, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        self.assertEqual(res["optimum"]["state"], "new")
        self.assertLess(res["optimum"]["score"], 25)
        self.assertEqual(len(res["steps"]), 15)
        ct = res["cost_trend"]
        self.assertGreater(ct["slope_per_step"], 0)
        self.assertGreater(ct["second_half_avg"], ct["first_half_avg"])
        self.assertGreater(ct["range_cost"], 0)
        self.assertIn(ct["trend_state"], ("up", "up_fast"))

    def test_hydrogen_last_model_and_timestamp(self) -> None:
        events = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-26T10:00:00Z",
                "content": "<USER_REQUEST>Test hydrogen</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-11-26T10:00:12Z",
                "input_tokens": 5000,
                "cache_read_tokens": 20000,
                "output_tokens": 300,
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-11-26T10:00:20Z",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            tp = self._write_transcript(td, events)
            res = sa.analyze_transcript(tp, "22222222-3333-4444-5555-666666666666")

        self.assertEqual(res["last_model"], "gemini-4-hydrogen-high")
        self.assertEqual(res["last_timestamp"], int(sa._parse_iso("2026-11-26T10:00:20Z").timestamp()))
        self.assertEqual(res["last_step_timestamp"], int(sa._parse_iso("2026-11-26T10:00:12Z").timestamp()))

    def test_unmetered_executor_model_steps_recorded(self) -> None:
        events = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-02T10:00:00Z",
                "content": "<USER_REQUEST>Fix bugs</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-medium",
                "created_at": "2026-12-02T10:00:05Z",
                "input_tokens": 20000,
                "cache_read_tokens": 10000,
                "output_tokens": 500,
                "tool_calls": [{"name": "exit_plan_mode", "args": {}}],
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "custom-group-hermes",
                "created_at": "2026-12-02T10:00:10Z",
                "tool_calls": [{"name": "read_file", "args": {"Path": "a.py"}}],
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "model": "custom-group-hermes",
                "created_at": "2026-12-02T10:00:15Z",
                "tool_calls": [{"name": "apply_edits", "args": {}}, {"name": "run_checks", "args": {}}],
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            tp = self._write_transcript(td, events)
            res = sa.analyze_transcript(tp, "33333333-4444-5555-6666-777777777777")

        # Bước Hermes không có token vẫn được ghi nhận nhưng không làm méo chi phí/ngữ cảnh
        self.assertEqual(res["token_step_count"], 1)
        self.assertEqual(res["model_step_count"], 3)
        self.assertEqual(len(res["steps"]), 3)
        self.assertEqual([s["has_usage"] for s in res["steps"]], [True, False, False])

        models = {m["model"]: m for m in res["models"]}
        self.assertEqual(models["gemini-4-neon-medium"]["steps"], 1)
        self.assertEqual(models["gemini-4-neon-medium"]["unmetered_steps"], 0)
        self.assertEqual(models["custom-group-hermes"]["steps"], 2)
        self.assertEqual(models["custom-group-hermes"]["unmetered_steps"], 2)
        self.assertEqual(models["custom-group-hermes"]["cost"], 0.0)

        turn = res["turns"][0]
        self.assertEqual(turn["step_count"], 3)
        self.assertEqual(turn["tool_calls"], 4)
        self.assertEqual(turn["output_tokens"], 500)

        neon_only = sa._step_cost_breakdown("gemini-4-neon-medium", 20000, 10000, 500)
        self.assertAlmostEqual(res["totals"]["total_cost"], neon_only["total_cost"])
        self.assertAlmostEqual(res["optimum"]["mean_cost"], neon_only["total_cost"])

    def test_hydrogen_and_neon_pricing(self) -> None:
        self.assertEqual(sa._get_pricing("gemini-4-hydrogen-high"), {"input": 1.50, "output": 7.50, "cached": 0.075})
        self.assertEqual(sa._get_pricing("gemini-4-neon-medium"), {"input": 3.00, "output": 15.00, "cached": 0.15})


if __name__ == "__main__":
    unittest.main()
