import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services import gemini_quota
from backend.services.clip_passes import apply_polish, apply_rank, build_polish_prompt, build_rank_prompt
from backend.services.llm_json import call_llm_json, parse_json_object

LINES = [(i * 5.0, i * 5.0 + 5.0, f"Kalimat nomor {i}.") for i in range(40)]


def clip(first, last, score=50, **extra):
    return {"start_line": first, "end_line": last, "start_time": LINES[first][0],
            "end_time": LINES[last][1], "virality_score": score, "title": f"c{first}", **extra}


class TestGeminiQuota(unittest.TestCase):
    def tearDown(self):
        gemini_quota.reset()

    def test_cooldown_and_expiry(self):
        gemini_quota.mark_exhausted("m1", "429 RESOURCE_EXHAUSTED", now=1000.0)
        self.assertTrue(gemini_quota.in_cooldown("m1", now=1000.0 + 60))
        self.assertEqual(gemini_quota.available(["m1", "m2"], now=1060.0), ["m2"])
        self.assertFalse(gemini_quota.in_cooldown("m1", now=1000.0 + gemini_quota.QUOTA_COOLDOWN_SECONDS + 1))

    def test_longer_requested_delay_wins(self):
        delay = gemini_quota.mark_exhausted("m1", "429 ... 'retryDelay': '7200s'", now=0.0)
        self.assertEqual(delay, 7200.0)

    def test_error_classification(self):
        self.assertTrue(gemini_quota.is_quota_error("429 RESOURCE_EXHAUSTED quota exceeded"))
        self.assertTrue(gemini_quota.is_auth_error("400 API key not valid. Please pass a valid API key."))
        self.assertFalse(gemini_quota.is_auth_error("503 UNAVAILABLE overloaded"))


class TestLlmJson(unittest.TestCase):
    def tearDown(self):
        gemini_quota.reset()

    def test_parse_fenced_and_trailing_comma(self):
        self.assertEqual(parse_json_object('```json\n{"a": [1, 2,],}\n```'), {"a": [1, 2]})
        self.assertEqual(parse_json_object('Sure: {"ok": true} done'), {"ok": True})
        self.assertIsNone(parse_json_object("no json"))

    def test_gemini_skips_cooled_model_and_marks_quota(self):
        calls = []

        def generate_content(model, contents, config):
            calls.append(model)
            if model == "m2":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return SimpleNamespace(text='{"selected": []}')

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        gemini_quota.mark_exhausted("m1", "429")
        out = asyncio.run(call_llm_json("p", provider="gemini", gemini_client=client, gemini_models=["m1", "m2", "m3"]))
        self.assertEqual(out, {"selected": []})
        self.assertEqual(calls, ["m2", "m3"])
        self.assertTrue(gemini_quota.in_cooldown("m2"))

    def test_gemini_auth_error_stops(self):
        calls = []

        def generate_content(model, contents, config):
            calls.append(model)
            raise RuntimeError("API key not valid")

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        out = asyncio.run(call_llm_json("p", provider="gemini", gemini_client=client, gemini_models=["a", "b"]))
        self.assertIsNone(out)
        self.assertEqual(calls, ["a"])

    def test_openai_compatible_raw_mode(self):
        with mock.patch("backend.services.openai_compatible_service.analyze_with_openai_compatible",
                        new=mock.AsyncMock(return_value={"polished": []})) as call:
            out = asyncio.run(call_llm_json("p", provider="openai_compatible", custom_base_url="http://x/v1", custom_model="m"))
        self.assertEqual(out, {"polished": []})
        self.assertTrue(call.call_args.kwargs["return_raw"])


class TestRank(unittest.TestCase):
    def setUp(self):
        self.clips = [clip(0, 3, 90), clip(10, 14, 70), clip(20, 25, 60), clip(30, 34, 40)]

    def test_prompt_contains_opening_and_closing_lines(self):
        prompt = build_rank_prompt(self.clips, LINES, 2, focus="bisnis", language_name="Indonesian")
        self.assertIn("Kalimat nomor 10.", prompt)
        self.assertIn("Kalimat nomor 14.", prompt)
        self.assertIn("bisnis", prompt)

    def test_selected_first_with_new_scores_rest_after(self):
        out = apply_rank(self.clips, {"selected": [{"id": 2, "score": 95}, {"id": 1, "score": 80}]}, min_keep=2)
        self.assertEqual([c["start_line"] for c in out], [20, 10, 0, 30])
        self.assertEqual(out[0]["virality_score"], 95)
        self.assertEqual(out[0]["global_rank"], 1)
        self.assertNotIn("global_rank", out[2])

    def test_invalid_or_too_small_selection_is_ignored(self):
        self.assertIs(apply_rank(self.clips, {"selected": [{"id": 99}]}, min_keep=1), self.clips)
        self.assertIs(apply_rank(self.clips, {"selected": [{"id": 1}]}, min_keep=3), self.clips)
        self.assertIs(apply_rank(self.clips, None, min_keep=1), self.clips)
        out = apply_rank(self.clips, {"selected": [{"id": 1}, {"id": 1}, {"id": "x"}]}, min_keep=1)
        self.assertEqual([c["start_line"] for c in out], [10, 0, 20, 30])


class TestPolish(unittest.TestCase):
    def setUp(self):
        self.clips = [clip(10, 13), clip(20, 23)]
        self.prompt, self.allowed = build_polish_prompt(self.clips, LINES, 15.0, 45.0)

    def test_prompt_marks_before_clip_after(self):
        self.assertIn("[BEFORE] #4", self.prompt)
        self.assertIn("[CLIP] #10", self.prompt)
        self.assertIn("[AFTER] #23", self.prompt)
        self.assertEqual(self.allowed[0], (4, 23))

    def test_valid_change_applied_with_new_times(self):
        out = apply_polish(self.clips, {"polished": [{"id": 0, "first": 9, "last": 15}]}, LINES, self.allowed, 15.0, 45.0)
        self.assertEqual((out[0]["start_line"], out[0]["end_line"]), (9, 15))
        self.assertEqual((out[0]["start_time"], out[0]["end_time"]), (45.0, 80.0))
        self.assertTrue(out[0]["polished"])
        self.assertEqual(out[1]["start_line"], 20)

    def test_change_that_grows_into_another_clip_is_rejected(self):
        clips = [clip(10, 13), clip(15, 18)]
        _, allowed = build_polish_prompt(clips, LINES, 15.0, 60.0)
        out = apply_polish(clips, {"polished": [{"id": 0, "first": 10, "last": 16}]}, LINES, allowed, 15.0, 60.0)
        self.assertEqual(out[0]["end_line"], 13)
        out = apply_polish(clips, {"polished": [{"id": 0, "first": 9, "last": 14}]}, LINES, allowed, 15.0, 60.0)
        self.assertEqual((out[0]["start_line"], out[0]["end_line"]), (9, 14))

    def test_out_of_range_or_bad_duration_rejected(self):
        bad = {"polished": [
            {"id": 0, "first": 2, "last": 12},    # outside shown range
            {"id": 1, "first": 20, "last": 20},   # 5 s < 15 s minimum
            {"id": 7, "first": 1, "last": 2},     # unknown clip
        ]}
        out = apply_polish(self.clips, bad, LINES, self.allowed, 15.0, 45.0)
        self.assertEqual([(c["start_line"], c["end_line"]) for c in out], [(10, 13), (20, 23)])
        self.assertTrue(all(not c.get("polished") for c in out))


class TestResponseSchema(unittest.TestCase):
    def test_rank_and_polish_markers_survive_the_response_model(self):
        from backend.schemas.analyze import ViralClip
        c = ViralClip(title="t", start_time=1.0, end_time=20.0, hook_time=2.0, virality_score=80,
                      key_quotes=[], transcript="x", global_rank=2, polished=True)
        dumped = c.model_dump()
        self.assertEqual(dumped["global_rank"], 2)
        self.assertTrue(dumped["polished"])
        plain = ViralClip(title="t", start_time=1.0, end_time=20.0, hook_time=2.0, virality_score=80,
                          key_quotes=[], transcript="x").model_dump()
        self.assertIsNone(plain["global_rank"])
        self.assertFalse(plain["polished"])


if __name__ == "__main__":
    unittest.main()
