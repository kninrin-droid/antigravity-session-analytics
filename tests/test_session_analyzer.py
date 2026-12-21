import json
import os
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
        self.assertEqual(res["tools"][0]["name"], "read_file")
        self.assertEqual(res["tools"][0]["count"], 1)
        self.assertGreater(res["tools"][0]["cost"], 0)

    def test_tool_costs_split_step_cost_without_double_counting(self) -> None:
        events = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Tool costs</USER_REQUEST>"},
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                "input_tokens": 20000, "cache_read_tokens": 10000, "output_tokens": 500,
                "tool_calls": [{"name": "alpha"}, {"name": "beta"}],
            },
            {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                "input_tokens": 4000, "cache_read_tokens": 0, "output_tokens": 100,
                "tool_calls": [{"name": "alpha"}],
            },
            {
                "step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 50,
            },
        ]
        old_magpie = os.environ.get(sa.MAGPIE_DATA_ENV)
        old_gemini = os.environ.get(sa.GEMINI_DIR_ENV)
        with tempfile.TemporaryDirectory() as td:
            os.environ[sa.MAGPIE_DATA_ENV] = str(pathlib.Path(td) / "no-magpie")
            os.environ[sa.GEMINI_DIR_ENV] = str(pathlib.Path(td) / "no-gemini")
            sa._INDEX_CACHE["key"] = None
            sa._INDEX_CACHE["value"] = None
            try:
                tp = self._write_transcript(td, events)
                res = sa.analyze_transcript(tp, "44444444-5555-6666-7777-888888888888")
            finally:
                for key, value in ((sa.MAGPIE_DATA_ENV, old_magpie), (sa.GEMINI_DIR_ENV, old_gemini)):
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                sa._INDEX_CACHE["key"] = None
                sa._INDEX_CACHE["value"] = None

        tools = {t["name"]: t for t in res["tools"]}
        step1 = sa._step_cost_breakdown("gemini-4-neon-medium", 20000, 10000, 500)["total_cost"]
        step2 = sa._step_cost_breakdown("gemini-4-neon-medium", 4000, 0, 100)["total_cost"]
        step3 = sa._step_cost_breakdown("gemini-4-neon-medium", 1000, 0, 50)["total_cost"]
        self.assertAlmostEqual(tools["alpha"]["cost"], step1 / 2 + step2)
        self.assertAlmostEqual(tools["beta"]["cost"], step1 / 2)
        self.assertAlmostEqual(sum(t["cost"] for t in res["tools"]), step1 + step2)
        self.assertAlmostEqual(res["totals"]["total_cost"], step1 + step2 + step3)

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

    def test_is_default_pricing_flag_on_steps(self) -> None:
        """Steps priced by the fallback table are flagged so the UI can zero them out."""
        events = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Mix models</USER_REQUEST>"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-medium",
                "input_tokens": 20000,
                "cache_read_tokens": 10000,
                "output_tokens": 500,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "custom-group-hermes",
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
            },
        ]
        old_magpie = os.environ.get(sa.MAGPIE_DATA_ENV)
        old_gemini = os.environ.get(sa.GEMINI_DIR_ENV)
        with tempfile.TemporaryDirectory() as td:
            os.environ[sa.MAGPIE_DATA_ENV] = str(pathlib.Path(td) / "no-magpie")
            os.environ[sa.GEMINI_DIR_ENV] = str(pathlib.Path(td) / "no-gemini")
            sa._INDEX_CACHE["key"] = None
            sa._INDEX_CACHE["value"] = None
            try:
                tp = self._write_transcript(td, events)
                res = sa.analyze_transcript(tp, "99999999-8888-7777-6666-555555555555")
            finally:
                for key, value in ((sa.MAGPIE_DATA_ENV, old_magpie), (sa.GEMINI_DIR_ENV, old_gemini)):
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                sa._INDEX_CACHE["key"] = None
                sa._INDEX_CACHE["value"] = None

        flags = {s["model"]: s["is_default_pricing"] for s in res["steps"]}
        self.assertFalse(flags["gemini-4-neon-medium"])
        self.assertTrue(flags["custom-group-hermes"])
        # Total cost still bills every step, including the default-priced one.
        neon = sa._step_cost_breakdown("gemini-4-neon-medium", 20000, 10000, 500)["total_cost"]
        default = sa._step_cost_breakdown("custom-group-hermes", 1000, 0, 100)["total_cost"]
        self.assertGreater(default, 0)
        self.assertAlmostEqual(res["totals"]["total_cost"], neon + default)

    def test_aggregates_subagent_steps_and_costs_without_skewing_context(self) -> None:
        main_id = "11111111-1111-1111-1111-111111111111"
        sub_id = "22222222-2222-2222-2222-222222222222"
        main_events = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-09T03:40:00Z",
                "content": "<USER_REQUEST>Open Gemini</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-12-09T03:40:05Z",
                "input_tokens": 50000,
                "cache_read_tokens": 10000,
                "output_tokens": 400,
                "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": "browser", "Role": "Gemini Inspector"}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-09T03:40:06Z",
                "content": f'Created the following subagent:\n{{\n  "conversationId": "{sub_id}"\n}}',
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-12-09T03:40:20Z",
                "input_tokens": 5000,
                "cache_read_tokens": 56000,
                "output_tokens": 200,
            },
        ]
        sub_events = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-tiered-high",
                "created_at": "2026-12-09T03:40:08Z",
                "input_tokens": 10000,
                "cache_read_tokens": 0,
                "output_tokens": 300,
                "tool_calls": [{"name": "webview_browser", "args": {}}],
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-tiered-high",
                "created_at": "2026-12-09T03:40:12Z",
                "input_tokens": 2000,
                "cache_read_tokens": 10000,
                "output_tokens": 150,
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            brain = pathlib.Path(td) / "brain"
            main_log = brain / main_id / ".system_generated" / "logs" / "transcript.jsonl"
            sub_log = brain / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
            main_log.parent.mkdir(parents=True)
            sub_log.parent.mkdir(parents=True)
            main_log.write_text("\n".join(json.dumps(e) for e in main_events), encoding="utf-8")
            sub_log.write_text("\n".join(json.dumps(e) for e in sub_events), encoding="utf-8")
            res = sa.analyze_transcript(main_log, main_id)

        self.assertEqual(res["model_step_count"], 4)
        self.assertEqual(res["tool_call_count"], 2)
        self.assertEqual(res["subagents"]["count"], 1)
        self.assertEqual(res["subagents"]["step_count"], 2)
        self.assertEqual(res["subagents"]["main_step_count"], 2)
        self.assertEqual(res["subagents"]["items"][0]["label"], "Gemini Inspector")
        self.assertEqual(res["totals"]["current_context"], 61000)
        self.assertEqual(res["totals"]["peak_context"], 61000)
        self.assertEqual(res["turns"][0]["step_count"], 4)
        self.assertEqual(res["turns"][0]["subagent_steps"], 2)
        self.assertEqual(res["turns"][0]["tool_calls"], 2)
        self.assertGreater(res["subagents"]["total_cost"], 0)
        self.assertAlmostEqual(
            res["totals"]["total_cost"],
            res["subagents"]["main_cost"] + res["subagents"]["total_cost"],
        )
        # Step keys remain unique even when main and subagent share step_index=0/1.
        self.assertEqual(len({s["step_key"] for s in res["steps"]}), 4)

    def test_compact_drops_current_context_immediately(self) -> None:
        events = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Compact test</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 180000, "cache_read_tokens": 0, "output_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 25000, "cache_read_tokens": 0, "output_tokens": 200},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = sa.analyze_transcript(self._write_transcript(td, events), "55555555-6666-7777-8888-999999999999")
        self.assertEqual(res["totals"]["current_context"], 25000)
        self.assertEqual(res["totals"]["peak_context"], 180000)

    def test_last_token_model_tracks_model_switch_and_ignores_unmetered_executor(self) -> None:
        events = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Switch</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 100},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "custom-group-hermes"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res1 = sa.analyze_transcript(self._write_transcript(td, events), "66666666-7777-8888-9999-aaaaaaaaaaaa")
        self.assertEqual(res1["last_token_model"], "gemini-4-neon-medium")

        events.append({"step_index": 3, "type": "PLANNER_RESPONSE", "model": "claude-opus-4", "input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 100})
        with tempfile.TemporaryDirectory() as td:
            res2 = sa.analyze_transcript(self._write_transcript(td, events), "66666666-7777-8888-9999-aaaaaaaaaaaa")
        self.assertEqual(res2["last_token_model"], "claude-opus-4")

    def test_cost_trend_uses_main_session_only(self) -> None:
        main_id = "77777777-1111-2222-3333-444444444444"
        sub_id = "88888888-1111-2222-3333-444444444444"
        main_events = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-10T10:00:00Z", "content": "<USER_REQUEST>Trend</USER_REQUEST>"},
        ]
        for i in range(1, 7):
            main_events.append({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "model": "claude-opus-4",
                "created_at": f"2026-12-10T10:00:{i:02d}Z",
                "input_tokens": 10000,
                "cache_read_tokens": 0,
                "output_tokens": i * 2000,
                "tool_calls": [{"name": "invoke_subagent", "args": {}}] if i == 1 else [],
            })
        main_events.append({
            "step_index": 7,
            "type": "GENERIC",
            "created_at": "2026-12-10T10:00:07Z",
            "content": f'Created the following subagent:\n{{\n  "conversationId": "{sub_id}"\n}}',
        })
        sub_events = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-12-10T10:00:10Z",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "output_tokens": 10,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-12-10T10:00:11Z",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "output_tokens": 10,
            },
        ]
        old_magpie = os.environ.get(sa.MAGPIE_DATA_ENV)
        old_gemini = os.environ.get(sa.GEMINI_DIR_ENV)
        with tempfile.TemporaryDirectory() as td:
            brain = pathlib.Path(td) / "brain"
            main_log = brain / main_id / ".system_generated" / "logs" / "transcript.jsonl"
            sub_log = brain / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
            main_log.parent.mkdir(parents=True)
            sub_log.parent.mkdir(parents=True)
            main_log.write_text("\n".join(json.dumps(e) for e in main_events), encoding="utf-8")
            sub_log.write_text("\n".join(json.dumps(e) for e in sub_events), encoding="utf-8")
            os.environ[sa.MAGPIE_DATA_ENV] = str(pathlib.Path(td) / "no-magpie")
            os.environ[sa.GEMINI_DIR_ENV] = str(pathlib.Path(td) / "no-gemini")
            sa._INDEX_CACHE["key"] = None
            sa._INDEX_CACHE["value"] = None
            try:
                res = sa.analyze_transcript(main_log, main_id)
            finally:
                for key, value in ((sa.MAGPIE_DATA_ENV, old_magpie), (sa.GEMINI_DIR_ENV, old_gemini)):
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                sa._INDEX_CACHE["key"] = None
                sa._INDEX_CACHE["value"] = None

        main_only = [s for s in res["steps"] if not s["is_subagent"] and s["has_usage"]]
        self.assertEqual(len(main_only), 6)
        self.assertEqual(res["subagents"]["token_step_count"], 2)
        self.assertEqual(res["cost_trend"], sa._analyze_cost_trend(main_only))
        self.assertGreater(res["cost_trend"]["slope_per_step"], 0)
        self.assertGreater(res["cost_trend"]["second_half_avg"], res["cost_trend"]["first_half_avg"])
        self.assertIn(res["cost_trend"]["trend_state"], ("up", "up_fast"))

    def test_tool_summary_unquotes_double_quoted_args(self) -> None:
        details = sa._extract_tool_details([
            {"name": "read_file", "args": {"Path": '"C:\\\\repo\\\\main.mjs"'}},
            {"name": "update_focus", "args": {"focus": '"Checking plugin"'}},
        ])
        self.assertEqual(details[0]["summary"], "main.mjs")
        self.assertEqual(details[1]["summary"], "Checking plugin")


class MagpiePricingTests(unittest.TestCase):
    """Pricing inherited from Magpie's portable data dir (models/providers/usage)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.magpie = root / "magpie" / "data"
        (self.magpie / "cache").mkdir(parents=True)
        self.gemini = root / "gemini"
        (self.gemini / "antigravity").mkdir(parents=True)
        self._old_env = {k: os.environ.get(k) for k in (sa.MAGPIE_DATA_ENV, sa.GEMINI_DIR_ENV)}
        os.environ[sa.MAGPIE_DATA_ENV] = str(self.magpie)
        os.environ[sa.GEMINI_DIR_ENV] = str(self.gemini)
        self._reset_index()

    def tearDown(self) -> None:
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._reset_index()
        self._tmp.cleanup()

    @staticmethod
    def _reset_index() -> None:
        sa._INDEX_CACHE["key"] = None
        sa._INDEX_CACHE["value"] = None

    def _write_fixtures(self, groups=None, usage_lines=None, custom=None) -> None:
        catalog = {
            # Reseller listed first on purpose: the official deepseek price must win.
            "kitani": {
                "models": {
                    "deepseek/deepseek-v4.1-flash-1017": {
                        "cost": {"input": 0.25, "output": 1.1, "cache_read": 0.006}
                    }
                }
            },
            "deepseek": {
                "models": {
                    "deepseek-v4-flash-vision-exp": {
                        "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
                        "canonical_model_id": "deepseek/deepseek-v4.1-flash-1017",
                    }
                }
            },
            "google": {
                "models": {
                    "gemini-4-hydrogen": {"cost": {"input": 1.5, "output": 7.5, "cache_read": 0.075}}
                }
            },
        }
        (self.magpie / "cache" / "models.json").write_text(json.dumps(catalog), encoding="utf-8")
        (self.magpie / "providers.json").write_text(json.dumps({"groups": groups or []}), encoding="utf-8")
        (self.gemini / "antigravity" / "custom_models.json").write_text(
            json.dumps({"models": custom or []}), encoding="utf-8"
        )
        if usage_lines:
            (self.magpie / "usage.jsonl").write_text(
                "\n".join(json.dumps(x) for x in usage_lines) + "\n", encoding="utf-8"
            )

    def test_custom_group_resolves_to_magpie_price(self) -> None:
        self._write_fixtures(
            groups=[{"id": "hermes", "pick": "riverai/deepseek-ai/DeepSeek-V4.1-Flash-1017"}],
            custom=[{"name": "models/group-hermes-high", "externalModelName": "group/hermes"}],
        )
        index = sa._magpie_index()
        self.assertIsNotNone(index)
        self.assertEqual(
            sa._resolve_model_alias("custom-group-hermes-high-38584c51f282", index),
            "riverai/deepseek-ai/deepseek-v4.1-flash-1017",
        )
        # Official deepseek price, not the kitani reseller price.
        self.assertEqual(
            sa._get_pricing("custom-group-hermes-high-38584c51f282"),
            {"input": 0.15, "output": 0.6, "cached": 0.003},
        )
        self.assertEqual(
            sa._get_pricing("gemini-4-hydrogen-high"),
            {"input": 1.5, "output": 7.5, "cached": 0.075},
        )

    def test_group_falls_back_to_usage_tail(self) -> None:
        self._write_fixtures(
            groups=[{"id": "hermes", "members": None}],
            usage_lines=[
                {"req": "group/hermes", "provider": "riverai", "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017"}
            ],
            custom=[{"name": "models/group-hermes", "externalModelName": "group/hermes"}],
        )
        self.assertEqual(
            sa._get_pricing("custom-group-hermes"),
            {"input": 0.15, "output": 0.6, "cached": 0.003},
        )

    def test_index_ignores_usage_changes_but_falls_back_to_usage_tail(self) -> None:
        self._write_fixtures(
            groups=[{"id": "hermes", "members": None}],
            usage_lines=[
                {"req": "group/hermes", "provider": "riverai", "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017"}
            ],
            custom=[{"name": "models/group-hermes", "externalModelName": "group/hermes"}],
        )
        first = sa._magpie_index()
        self.assertIsNotNone(first)
        first_key = sa._INDEX_CACHE["key"]
        (self.magpie / "usage.jsonl").write_text(
            json.dumps({"req": "group/hermes", "provider": "google", "model": "gemini-4-hydrogen"}) + "\n"
            + json.dumps({"req": "group/other", "provider": "riverai", "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017"}) + "\n",
            encoding="utf-8",
        )
        self._reset_index()
        second = sa._magpie_index()
        self.assertEqual(sa._INDEX_CACHE["key"], first_key)
        self.assertEqual(second, first)
        self.assertEqual(
            sa._get_pricing("custom-group-hermes"),
            {"input": 1.5, "output": 7.5, "cached": 0.075},
        )

    def test_missing_magpie_falls_back_to_builtin(self) -> None:
        os.environ[sa.MAGPIE_DATA_ENV] = str(self.magpie / "does-not-exist")
        self._reset_index()
        self.assertEqual(
            sa._get_pricing("custom-group-hermes-high-38584c51f282"),
            sa.MODEL_PRICING["default"],
        )


class ProxyRouteSubagentTests(unittest.TestCase):
    MAIN_ID = "aaaaaaaa-1111-2222-3333-444444444444"
    SUB_ID = "bbbbbbbb-1111-2222-3333-444444444444"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.brain = root / "brain"
        self.magpie = root / "magpie" / "data"
        (self.magpie / "cache").mkdir(parents=True)
        self.gemini = root / "gemini"
        (self.gemini / "antigravity").mkdir(parents=True)
        self._old_env = {k: os.environ.get(k) for k in (sa.MAGPIE_DATA_ENV, sa.GEMINI_DIR_ENV)}
        os.environ[sa.MAGPIE_DATA_ENV] = str(self.magpie)
        os.environ[sa.GEMINI_DIR_ENV] = str(self.gemini)
        self._reset_index()
        self._write_magpie_fixtures()

    def tearDown(self) -> None:
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._reset_index()
        self._tmp.cleanup()

    @staticmethod
    def _reset_index() -> None:
        sa._INDEX_CACHE["key"] = None
        sa._INDEX_CACHE["value"] = None

    def _write_magpie_fixtures(self, usage_lines=None) -> None:
        catalog = {
            "deepseek": {
                "models": {
                    "deepseek-v4.1-flash": {
                        "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
                    }
                }
            },
            "google": {
                "models": {
                    "gemini-4-hydrogen": {"cost": {"input": 1.5, "output": 7.5, "cache_read": 0.075}},
                }
            },
        }
        (self.magpie / "cache" / "models.json").write_text(json.dumps(catalog), encoding="utf-8")
        (self.magpie / "providers.json").write_text(json.dumps({"groups": []}), encoding="utf-8")
        (self.gemini / "antigravity" / "custom_models.json").write_text(
            json.dumps({"models": []}), encoding="utf-8"
        )
        if usage_lines is not None:
            (self.magpie / "usage.jsonl").write_text(
                "\n".join(json.dumps(x) for x in usage_lines) + ("\n" if usage_lines else ""),
                encoding="utf-8",
            )

    def _write_session(self, sub_events, main_tokens=None):
        m_in, m_cache, m_out = main_tokens or (1000, 0, 50)
        main_events = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-19T03:04:00Z",
                "content": "<USER_REQUEST>Proxy route</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "created_at": "2026-12-19T03:04:05Z",
                "input_tokens": m_in,
                "cache_read_tokens": m_cache,
                "output_tokens": m_out,
                "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": "browser", "Role": "Task Executor"}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-19T03:04:06Z",
                "content": f'Created the following subagent:\n{{\n  "conversationId": "{self.SUB_ID}"\n}}',
            },
        ]
        main_log = self.brain / self.MAIN_ID / ".system_generated" / "logs" / "transcript.jsonl"
        sub_log = self.brain / self.SUB_ID / ".system_generated" / "logs" / "transcript.jsonl"
        main_log.parent.mkdir(parents=True, exist_ok=True)
        sub_log.parent.mkdir(parents=True, exist_ok=True)
        main_log.write_text("\n".join(json.dumps(e) for e in main_events), encoding="utf-8")
        sub_log.write_text("\n".join(json.dumps(e) for e in sub_events), encoding="utf-8")
        return sa.analyze_transcript(main_log, self.MAIN_ID)

    def test_proxy_routed_subagent_overrides_model_and_cost(self) -> None:
        self._write_magpie_fixtures(usage_lines=[{
            "t": "2026-12-19T10:04:58.445573+07:00",
            "agent": "antigravity",
            "provider": "workbuddy-ai",
            "model": "deepseek-v4.1-flash",
            "req": "group/subagents",
            "in": 500000,
            "cache_read": 0,
            "out": 10000,
        }])
        sub_events = [
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-19T03:04:58Z",
                "content": "<SYSTEM_MESSAGE>\n[antigravity-subagent-route:fe3ff184-2e32-427d-97cc-da496d865ede]\n</SYSTEM_MESSAGE>",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "created_at": "2026-12-19T03:04:58Z",
                "input_tokens": 500000,
                "cache_read_tokens": 0,
                "output_tokens": 10000,
            },
        ]
        res = self._write_session(sub_events, main_tokens=(1000, 0, 50))
        sub_step = next(s for s in res["steps"] if s["is_subagent"] and s["has_usage"])
        self.assertEqual(sub_step["model"], "workbuddy-ai/deepseek-v4.1-flash")
        self.assertEqual(res["subagents"]["items"][0]["model"], "workbuddy-ai/deepseek-v4.1-flash")
        expected = sa._step_cost_breakdown("workbuddy-ai/deepseek-v4.1-flash", 500000, 0, 10000)
        old = sa._step_cost_breakdown("gemini-helium-high", 500000, 0, 10000)
        self.assertAlmostEqual(sub_step["cost"], expected["total_cost"])
        self.assertNotAlmostEqual(sub_step["cost"], old["total_cost"])
        self.assertFalse(sub_step["is_default_pricing"])
        self.assertAlmostEqual(res["subagents"]["items"][0]["cost"], expected["total_cost"])
        self.assertEqual(res["primary_model"], "gemini-4-hydrogen-high")
        models = {m["model"]: m for m in res["models"]}
        self.assertIn("workbuddy-ai/deepseek-v4.1-flash", models)
        self.assertAlmostEqual(models["workbuddy-ai/deepseek-v4.1-flash"]["cost"], expected["total_cost"])

    def test_proxy_route_ignores_missing_marker_or_mismatched_usage(self) -> None:
        self._write_magpie_fixtures(usage_lines=[{
            "t": "2026-12-19T10:04:58.445573+07:00",
            "agent": "antigravity",
            "provider": "workbuddy-ai",
            "model": "deepseek-v4.1-flash",
            "in": 500000,
            "cache_read": 0,
            "out": 10000,
        }])
        sub_events_no_marker = [{
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-helium-high",
            "created_at": "2026-12-19T03:04:58Z",
            "input_tokens": 500000,
            "cache_read_tokens": 0,
            "output_tokens": 10000,
        }]
        res = self._write_session(sub_events_no_marker, main_tokens=(1000, 0, 50))
        sub_step = next(s for s in res["steps"] if s["is_subagent"] and s["has_usage"])
        self.assertEqual(sub_step["model"], "gemini-helium-high")
        self.assertEqual(res["subagents"]["items"][0]["model"], "gemini-helium-high")

        sub_events_mismatch = [
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-19T03:04:58Z",
                "content": "[antigravity-subagent-route:fe3ff184-2e32-427d-97cc-da496d865ede]",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "created_at": "2026-12-19T03:05:40Z",
                "input_tokens": 500000,
                "cache_read_tokens": 0,
                "output_tokens": 10000,
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "created_at": "2026-12-19T03:04:58Z",
                "input_tokens": 500001,
                "cache_read_tokens": 0,
                "output_tokens": 10000,
            },
        ]
        res2 = self._write_session(sub_events_mismatch, main_tokens=(1000, 0, 50))
        for s in res2["steps"]:
            if s["is_subagent"] and s["has_usage"]:
                self.assertEqual(s["model"], "gemini-helium-high")
        self.assertEqual(res2["subagents"]["items"][0]["model"], "gemini-helium-high")

    def test_proxy_route_picks_nearest_entry_without_reuse(self) -> None:
        self._write_magpie_fixtures(usage_lines=[
            {
                "t": "2026-12-19T10:05:08+07:00",
                "agent": "antigravity",
                "provider": "workbuddy-ai",
                "model": "deepseek-v4.1-flash",
                "in": 1000,
                "cache_read": 500,
                "out": 100,
            },
            {
                "t": "2026-12-19T10:05:43+07:00",
                "agent": "antigravity",
                "provider": "riverai",
                "model": "deepseek-v4.1-flash",
                "in": 1000,
                "cache_read": 500,
                "out": 100,
            },
            {
                "t": "2026-12-19T10:05:48+07:00",
                "agent": "antigravity",
                "provider": "other",
                "model": "deepseek-v4.1-flash",
                "in": 1000,
                "cache_read": 500,
                "out": 100,
            },
        ])
        sub_events = [
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-19T03:04:58Z",
                "content": "[antigravity-subagent-route:fe3ff184-2e32-427d-97cc-da496d865ede]",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "created_at": "2026-12-19T03:04:58Z",
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 100,
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "created_at": "2026-12-19T03:05:23Z",
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 100,
            },
        ]
        res = self._write_session(sub_events, main_tokens=(1000, 0, 50))
        sub_steps = [s for s in res["steps"] if s["is_subagent"] and s["has_usage"]]
        self.assertEqual(len(sub_steps), 2)
        self.assertEqual(sub_steps[0]["model"], "workbuddy-ai/deepseek-v4.1-flash")
        self.assertEqual(sub_steps[1]["model"], "riverai/deepseek-v4.1-flash")


if __name__ == "__main__":
    unittest.main()
