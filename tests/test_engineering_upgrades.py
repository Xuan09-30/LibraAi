import os
import sys
import unittest
from unittest.mock import MagicMock, patch
import numpy as np

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.memory import SemanticMemory
from core.persona import PersonaEngine
from core.llm import LocalLLM
from core.orchestrator import SupervisorHub
from core.stt import SpeechToText
from core.vad import SileroVADDetector
from core.model_manager import ModelManager


class TestEngineeringUpgrades(unittest.TestCase):
    def test_markov_rolling_summary_bounded_and_deduplicated(self):
        mem = SemanticMemory(db_path=":memory:")
        for i in range(25):
            turns = [
                {"role": "user", "content": f"User question number {i} about connections board"},
                {"role": "assistant", "content": f"Assistant answer number {i} explaining puzzle logic"},
            ]
            # Deliberately fold twice to verify adjacent deduplication too
            mem.fold_conversation_into_markov(turns, current_goal="Solve Connections")
            state = mem.fold_conversation_into_markov(turns, current_goal="Solve Connections")

        rs = state["rolling_summary"]
        self.assertLessEqual(len(rs), 900, f"rolling_summary grew unboundedly: len={len(rs)}")
        segments = [s.strip() for s in rs.split(" | ") if s.strip()]
        self.assertLessEqual(len(segments), 6)
        self.assertIn("number 24", rs)
        self.assertNotIn("number 0", rs)

    def test_lesson_recall_rejects_stopword_false_positives(self):
        mem = SemanticMemory(db_path=":memory:")
        mem.record_correction("open my project folder", "OldDrafts", "LibraAi")
        mem.record_correction("navigate cinejoy.pk", "ad popups and delays", "dismiss popups")

        # Unrelated conversational sentence sharing only stopwords ("and") must not match
        false_hits = mem.recall_lesson_objects("I tried cork, cork, plug, and set.")
        self.assertEqual(false_hits, [])

        # Genuine query still matches cleanly
        true_hits = mem.recall_lesson_objects("open my project folder")
        self.assertEqual(len(true_hits), 1)
        self.assertEqual(true_hits[0]["corrected_action"], "LibraAi")

    def test_record_turn_deduplication_and_history_depth(self):
        llm = LocalLLM()
        llm.conversation_history = []
        llm._record_turn("Hello Libra", "Hi Chen Xuan.")
        # Immediate duplicate call (e.g. caller + _process_response) must be ignored
        llm._record_turn("Hello Libra", "Hi Chen Xuan.")
        self.assertEqual(len(llm.conversation_history), 2)

        # Up to 10 messages (5 turns) retained before folding
        for i in range(4):
            llm._record_turn(f"Turn {i}", f"Reply {i}")
        self.assertEqual(len(llm.conversation_history), 10)

    def test_screen_match_phrases_and_context_continuity(self):
        llm = LocalLLM()
        hub = SupervisorHub(llm=llm)

        screen_phrases = [
            "look back my screen, guess again",
            "Hey Libra, I said read back my screen of the connections and guess it again.",
            "look at the screen again",
            "check my screen again",
            "inspect my screen",
        ]
        for q in screen_phrases:
            plan = hub.plan_or_execute(q, dry_run=True)
            self.assertEqual(plan.get("action"), "analyze_screen", f"Failed to route '{q}' to analyze_screen (got {plan.get('action')})")

    def test_router_preserves_chat_model_keep_alive(self):
        llm = LocalLLM()
        captured_payloads = []

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "message": {"content": '{"action": "chat", "query": ""}'},
                    "prompt_eval_count": 100,
                    "eval_count": 10,
                    "eval_duration": 100000000,
                }

        def _fake_post(url, json=None, timeout=None):
            captured_payloads.append(json)
            return _FakeResp()

        with patch("core.llm.requests.post", side_effect=_fake_post):
            llm.call_ollama(
                model="qwen3:8b",
                prompt='Query: "tell me a story"',
                system_prompt="Classify",
                as_json=True,
                include_history=False,
            )
            llm.call_ollama(
                model="qwen3:8b",
                prompt="tell me a story",
                system_prompt="Static sys",
                extra_context="Dynamic context tail",
                include_history=True,
            )

        self.assertEqual(captured_payloads[0]["keep_alive"], "15m")
        self.assertEqual(captured_payloads[1]["keep_alive"], "15m")
        self.assertEqual(captured_payloads[1]["messages"][0]["content"], "Static sys")
        self.assertEqual(captured_payloads[1]["messages"][1]["content"], "Dynamic context tail")

    def test_persona_static_addon_for_kv_cache(self):
        persona = PersonaEngine()
        a1 = persona.get_system_prompt_addon()
        persona.humanize_response("Booting up Chrome.", "open_app", {"target": "Chrome"})
        a2 = persona.get_system_prompt_addon()
        self.assertEqual(a1, a2)
        self.assertIn("Booting up Chrome", persona.get_recent_phrases_hint())

    def test_stt_per_segment_no_speech_filtering(self):
        stt = object.__new__(SpeechToText)
        stt.use_faster = True
        stt.device = "cpu"
        stt.initial_prompt = ""

        class _Seg:
            def __init__(self, text, nsp, avg_lp=-0.25):
                self.text = text
                self.no_speech_prob = nsp
                self.avg_logprob = avg_lp

        class _Info:
            pass

        mock_model = MagicMock()
        # Segment 1 is real speech, Segment 2 is a silent pause (nsp=0.90, low avg_logprob), Segment 3 is speech
        mock_model.transcribe.return_value = (
            iter([
                _Seg("No I meant it's all wrong,", 0.12, -0.2),
                _Seg("...", 0.90, -1.4),
                _Seg("look back my screen and guess again.", 0.18, -0.3),
            ]),
            _Info(),
        )
        stt.model = mock_model

        audio = np.ones(16000, dtype=np.float32) * 0.2
        out = stt.transcribe(audio)
        self.assertIn("wrong", out)
        self.assertIn("guess again", out)

    def test_vad_preroll_and_hysteresis(self):
        vad = object.__new__(SileroVADDetector)
        vad.sample_rate = 16000
        vad.silence_cutoff_sec = 1.6
        vad.speech_threshold = 0.48
        vad.sustain_threshold = 0.30
        vad.pre_speech_frames = 3
        vad.frame_samples = 512
        vad.max_silence_frames = 3

        probs = iter([0.10, 0.10, 0.65, 0.35, 0.10, 0.10, 0.10])
        vad.model = MagicMock(side_effect=lambda t, sr: MagicMock(item=lambda p=next(probs): p))
        vad.reset()

        chunk = (np.ones(512, dtype=np.int16) * 500).tobytes()
        # 2 silent frames -> buffered into pre_buffer
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        # Onset -> prepends 2 pre_buffer frames + current = 3 frames
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        self.assertTrue(vad.has_spoken)
        self.assertEqual(len(vad.audio_buffer), 3)
        self.assertGreaterEqual(vad.last_prob, 0.6)
        # Soft sustain frame (0.35 >= 0.30) keeps consecutive_silence == 0
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        self.assertEqual(vad.consecutive_silence, 0)
        # 3 genuine silence frames trigger utterance end
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        self.assertEqual(vad.process_chunk(chunk), (False, None))
        done, full_audio = vad.process_chunk(chunk)
        self.assertTrue(done)
        self.assertIsNotNone(full_audio)
        # 2 pre_buffer + 1 onset + 1 sustain + 3 trailing silence = 7 frames * 512 samples
        self.assertEqual(len(full_audio), 7 * 512)

    def test_model_manager_no_self_eviction_on_consecutive_vision(self):
        mgr = ModelManager()
        mgr.available_models = ["qwen3:8b", "qwen2.5vl:7b"]
        mgr.current_loaded_model = "qwen2.5vl:7b"
        evict_count_before = len(mgr.eviction_history)
        spec = mgr.acquire_model("vision", dry_run=True)
        self.assertEqual(spec["active_model"], "qwen2.5vl:7b")
        self.assertEqual(len(mgr.eviction_history), evict_count_before)


if __name__ == "__main__":
    unittest.main()
