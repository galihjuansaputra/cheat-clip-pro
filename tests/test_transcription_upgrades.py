import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.caption_parser import extract_reactions, parse_json3, words_for_range
from backend.services import local_transcribe
from backend.services.youtube_service import normalize_transcript

JSON3 = {
    "events": [
        {"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "[Music]"}]},
        {"tStartMs": 2000, "dDurationMs": 3000, "segs": [
            {"utf8": "ini"}, {"utf8": " modal", "tOffsetMs": 400}, {"utf8": " awalnya", "tOffsetMs": 900}]},
        {"tStartMs": 4500, "dDurationMs": 10, "aAppend": 1, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 4600, "dDurationMs": 2500, "segs": [
            {"utf8": "cuma"}, {"utf8": " sejuta", "tOffsetMs": 500}, {"utf8": " [tertawa]", "tOffsetMs": 1200}]},
    ]
}


class TestJson3Parser(unittest.TestCase):
    def setUp(self):
        self.lines = parse_json3(JSON3)

    def test_reaction_only_event_is_dropped_but_kinds_kept_elsewhere(self):
        self.assertEqual([ln["text"] for ln in self.lines], ["ini modal awalnya", "cuma sejuta"])

    def test_word_timings_from_offsets(self):
        words = self.lines[0]["words"]
        self.assertEqual([w["word"] for w in words], ["ini", "modal", "awalnya"])
        self.assertAlmostEqual(words[1]["start"], 2.4)
        self.assertAlmostEqual(words[0]["end"], 2.4)          # runs to next word
        self.assertLessEqual(words[-1]["end"], self.lines[1]["start"])  # clamped at next line

    def test_reactions_recorded(self):
        self.assertEqual(self.lines[1]["reactions"], ["laughter"])
        self.assertNotIn("tertawa", self.lines[1]["text"])

    def test_overlapping_lines_are_clamped(self):
        a, b = self.lines
        self.assertLessEqual(a["start"] + a["duration"], b["start"] + 1e-6)

    def test_rolling_repeat_keeps_only_new_text(self):
        data = {"events": [
            {"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "halo semua"}]},
            {"tStartMs": 1000, "dDurationMs": 1000, "segs": [{"utf8": "halo semua apa kabar"}]},
        ]}
        self.assertEqual([ln["text"] for ln in parse_json3(data)], ["halo semua", "apa kabar"])

    def test_extract_reactions_keeps_unknown_brackets(self):
        text, kinds = extract_reactions("[Applause] lihat [catatan] ini")
        self.assertEqual(kinds, ["applause"])
        self.assertIn("[catatan]", text)

    def test_normalize_keeps_words_and_reactions(self):
        norm = normalize_transcript(self.lines)
        self.assertIn("words", norm[0])
        self.assertEqual(norm[1]["reactions"], ["laughter"])


class TestManualCaptions(unittest.TestCase):
    def test_manual_caption_lines_get_no_invented_word_times(self):
        data = {"events": [
            {"tStartMs": 1200, "dDurationMs": 2160, "segs": [{"utf8": "All right, so here we are"}]},
            {"tStartMs": 5318, "dDurationMs": 2656, "segs": [{"utf8": "the cool thing about these guys"}]},
        ]}
        lines = parse_json3(data)
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("words" not in ln for ln in lines))
        self.assertEqual(words_for_range(lines, 0.0, 10.0), [])

    def test_partial_word_coverage_falls_back(self):
        lines = parse_json3(JSON3) + [{"text": "tanpa timing", "start": 7.5, "duration": 2.0}]
        self.assertEqual(words_for_range(lines, 2.0, 9.0), [])
        self.assertTrue(words_for_range(lines, 2.0, 7.0))


class TestAutoCaptionMultiTokenSegments(unittest.TestCase):
    def test_multi_token_segment_is_spread_in_auto_doc(self):
        single = [{"tStartMs": i * 1000, "dDurationMs": 1000,
                   "segs": [{"utf8": f"w{i}a"}, {"utf8": f" w{i}b", "tOffsetMs": 500}]} for i in range(15)]
        odd = {"tStartMs": 20000, "dDurationMs": 2000,
               "segs": [{"utf8": "Kalista ikut naik"}, {"utf8": " juga", "tOffsetMs": 1500}]}
        lines = parse_json3({"events": single + [odd]})
        words = lines[-1]["words"]
        self.assertEqual([w["word"] for w in words], ["Kalista", "ikut", "naik", "juga"])
        self.assertEqual([w["start"] for w in words], [20.0, 20.5, 21.0, 21.5])
        self.assertTrue(words_for_range(lines, 0.0, 22.0))

    def test_manual_doc_still_gets_no_words(self):
        data = {"events": [{"tStartMs": i * 3000, "dDurationMs": 3000, "segs": [{"utf8": f"kalimat manual nomor {i}"}]}
                           for i in range(30)]}
        self.assertTrue(all("words" not in ln for ln in parse_json3(data)))


class TestCaptionWordLines(unittest.TestCase):
    def setUp(self):
        from backend.services import render_service
        self.rs = render_service
        render_service._CAPTION_WORD_LINES.clear()

    def test_fetches_once_per_video_and_caches(self):
        fetched = [{"text": "halo", "start": 0.0, "duration": 1.0,
                    "words": [{"word": "halo", "start": 0.0, "end": 1.0}]}]
        with mock.patch("backend.services.youtube_service.fetch_transcript_ytdlp", return_value=fetched) as f:
            a = asyncio.run(self.rs.caption_word_lines("https://www.youtube.com/watch?v=BgKpSJoqs9Q"))
            b = asyncio.run(self.rs.caption_word_lines("https://youtu.be/BgKpSJoqs9Q"))
        self.assertEqual(a, fetched)
        self.assertEqual(b, fetched)
        self.assertEqual(f.call_count, 1)

    def test_lines_without_words_are_not_used(self):
        with mock.patch("backend.services.youtube_service.fetch_transcript_ytdlp",
                        return_value=[{"text": "x", "start": 0.0, "duration": 1.0}]):
            self.assertEqual(asyncio.run(self.rs.caption_word_lines("https://www.youtube.com/watch?v=BgKpSJoqs9Q")), [])

    def test_non_youtube_url_skips_fetch(self):
        with mock.patch("backend.services.youtube_service.fetch_transcript_ytdlp") as f:
            self.assertEqual(asyncio.run(self.rs.caption_word_lines("https://www.twitch.tv/videos/123")), [])
        f.assert_not_called()


class TestWordsForRange(unittest.TestCase):
    def test_relative_words_inside_range(self):
        lines = parse_json3(JSON3)
        words = words_for_range(lines, 2.3, 5.0)  # "sejuta" starts at 5.1
        self.assertEqual([w["word"] for w in words], ["ini", "modal", "awalnya", "cuma"])
        self.assertEqual(words[0]["start"], 0.0)
        self.assertTrue(all(0.0 <= w["start"] <= w["end"] <= 2.7 for w in words))

    def test_no_word_timings_returns_empty(self):
        self.assertEqual(words_for_range([{"start": 0, "end": 5, "text": "x"}], 0, 5), [])


class TestLocalTranscribe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media = Path(self.tmp.name) / "clip.mp4"
        self.media.write_bytes(os.urandom(4096))
        self.cache = Path(self.tmp.name) / "cache"
        self.whisper_lines = [{"text": "halo", "start": 0.0, "duration": 1.0}]

    def tearDown(self):
        self.tmp.cleanup()

    def test_provider_env(self):
        with mock.patch.dict(os.environ, {"LOCAL_TRANSCRIBE_PROVIDER": "faster-whisper"}):
            self.assertEqual(local_transcribe.selected_provider(), "faster_whisper")
        with mock.patch.dict(os.environ, {"LOCAL_TRANSCRIBE_PROVIDER": "nope"}):
            self.assertEqual(local_transcribe.selected_provider(), "whisper")

    def test_cache_hit_skips_transcription(self):
        fallback = mock.Mock(return_value=self.whisper_lines)
        first = local_transcribe.transcribe_with_provider(self.media, "id", self.cache, fallback, provider="whisper")
        second = local_transcribe.transcribe_with_provider(self.media, "id", self.cache, fallback, provider="whisper")
        self.assertEqual(first, second)
        self.assertEqual(fallback.call_count, 1)

    def test_language_is_part_of_cache_key(self):
        fallback = mock.Mock(return_value=self.whisper_lines)
        local_transcribe.transcribe_with_provider(self.media, "id", self.cache, fallback, provider="whisper")
        local_transcribe.transcribe_with_provider(self.media, "en", self.cache, fallback, provider="whisper")
        self.assertEqual(fallback.call_count, 2)

    def test_groq_without_key_falls_back_and_does_not_poison_cache(self):
        fallback = mock.Mock(return_value=self.whisper_lines)
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            lines = local_transcribe.transcribe_with_provider(self.media, "id", self.cache, fallback, provider="groq")
        self.assertEqual(lines, self.whisper_lines)
        groq_cache = local_transcribe.cache_path(self.cache, self.media, "groq", "id")
        self.assertFalse(groq_cache.exists())

    def test_missing_faster_whisper_falls_back(self):
        fallback = mock.Mock(return_value=self.whisper_lines)
        with mock.patch.object(local_transcribe, "transcribe_faster_whisper", side_effect=ImportError):
            lines = local_transcribe.transcribe_with_provider(self.media, None, self.cache, fallback, provider="faster_whisper")
        self.assertEqual(lines, self.whisper_lines)

    def test_groq_request_and_word_attachment(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {
            "segments": [{"start": 0.0, "end": 2.0, "text": " halo semua"}, {"start": 2.0, "end": 4.0, "text": " apa kabar"}],
            "words": [{"word": "halo", "start": 0.1, "end": 0.5}, {"word": "semua", "start": 0.6, "end": 1.1},
                      {"word": "apa", "start": 2.1, "end": 2.4}, {"word": "kabar", "start": 2.5, "end": 3.0}],
        }
        chunk = Path(self.tmp.name) / "chunk.ogg"
        chunk.write_bytes(b"ogg")
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), \
                mock.patch.object(local_transcribe, "_extract_opus_chunks", return_value=[(str(chunk), 1200.0)]), \
                mock.patch("requests.post", return_value=resp) as post:
            lines = local_transcribe.transcribe_groq(self.media, "id", None)
        sent = dict((k, v) for k, v in post.call_args.kwargs["data"] if k != "timestamp_granularities[]")
        self.assertEqual(sent["language"], "id")
        self.assertEqual(sent["response_format"], "verbose_json")
        self.assertEqual([ln["text"] for ln in lines], ["halo semua", "apa kabar"])
        self.assertAlmostEqual(lines[0]["start"], 1200.0)        # chunk offset applied
        self.assertEqual([w["word"] for w in lines[1]["words"]], ["apa", "kabar"])

    def test_engine_entry_point_uses_dispatcher(self):
        import backend.video_engine as engine
        with mock.patch("backend.services.local_transcribe.transcribe_with_provider", return_value=self.whisper_lines) as disp:
            out = engine.transcribe_local_video_file(self.media, None, "id")
        self.assertEqual(out, self.whisper_lines)
        self.assertEqual(disp.call_args.args[1], "id")


if __name__ == "__main__":
    unittest.main()
