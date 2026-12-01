import os
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.audio_capture import WASAPIAudioCapture
from core.vad import (
    BargeInController,
    SileroVADDetector,
    load_vad_config,
)
from core.vram_governor import get_vram_governor


class FakeSileroModel:
    """Deterministic CPU Silero VAD double driven by frame RMS energy."""

    def __init__(self, energy_threshold: float = 0.02):
        self.energy_threshold = energy_threshold
        self.reset_calls = 0
        self.call_count = 0

    def reset_states(self):
        self.reset_calls += 1

    def __call__(self, tensor, sample_rate: int):
        self.call_count += 1
        arr = tensor.numpy() if hasattr(tensor, "numpy") else np.asarray(tensor, dtype=np.float32)
        rms = float(np.sqrt(np.mean(arr ** 2))) if arr.size > 0 else 0.0
        return 0.92 if rms >= self.energy_threshold else 0.05


def _make_pcm_frame(amplitude: float = 0.0, freq: float = 400.0, n: int = 512, sr: int = 16000) -> bytes:
    if amplitude <= 0.0:
        return b"\x00" * (n * 2)
    t = np.arange(n, dtype=np.float32) / float(sr)
    wave = amplitude * np.sin(2.0 * np.pi * freq * t)
    return np.clip(wave * 32767.0, -32768, 32767).astype(np.int16).tobytes()


@pytest.fixture(autouse=True)
def reset_gaming_mode():
    gov = get_vram_governor()
    gov.stop()
    gov.set_override_mode("off", dry_run=True)
    yield gov
    gov.set_override_mode("auto", dry_run=True)
    gov.gaming_lite_mode = False


def test_default_vad_config_cpu_only_and_runtime_tuning():
    cfg = load_vad_config()
    assert cfg["silence_cutoff_sec"] == 1.0
    assert cfg["barge_in_enabled"] is True
    assert cfg["barge_in_false_trigger_limit"] == 3
    assert cfg["barge_in_false_trigger_window_sec"] == 30.0

    fake_model = FakeSileroModel()
    vad = SileroVADDetector(sample_rate=16000, model=fake_model)
    assert vad.device == "cpu"
    assert vad.silence_cutoff_sec == 1.0
    assert vad.min_speech_frames == 3

    # Clamping within [0.3, 3.0]
    assert vad.set_silence_cutoff(0.1) == 0.3
    assert vad.set_silence_cutoff(9.9) == 3.0
    assert vad.set_silence_cutoff(1.4) == 1.4
    assert vad.max_silence_frames == int(round(1.4 / (512 / 16000)))

    assert vad.set_speech_threshold(0.05) == 0.2
    assert vad.set_speech_threshold(0.99) == 0.9


def test_mid_sentence_pause_does_not_cut_off_and_1s_silence_completes():
    fake_model = FakeSileroModel()
    vad = SileroVADDetector(sample_rate=16000, silence_cutoff_sec=1.0, min_speech_frames=3, model=fake_model)

    speech_frame = _make_pcm_frame(amplitude=0.35)
    silence_frame = _make_pcm_frame(amplitude=0.0)

    # 1. Speak for ~320ms (10 frames)
    for _ in range(10):
        done, audio = vad.process_chunk(speech_frame)
        assert not done and audio is None
    assert vad.has_spoken is True
    assert vad.last_prob >= 0.90

    # 2. Pause mid-sentence for ~0.5s (16 frames < 31 frames needed for 1.0s cutoff)
    for _ in range(16):
        done, audio = vad.process_chunk(silence_frame)
        assert not done and audio is None
    assert vad.has_spoken is True

    # 3. Resume speaking for ~320ms (resets silence counter)
    for _ in range(10):
        done, audio = vad.process_chunk(speech_frame)
        assert not done and audio is None
    assert vad.consecutive_silence == 0

    # 4. Stop speaking for 1.0s -> completes cleanly and resets LSTM states
    resets_before = fake_model.reset_calls
    completed_audio = None
    for _ in range(vad.max_silence_frames + 2):
        done, audio = vad.process_chunk(silence_frame)
        if done:
            completed_audio = audio
            break

    assert completed_audio is not None
    assert len(completed_audio) >= 512 * 36
    assert vad.has_spoken is False
    assert fake_model.reset_calls > resets_before


def test_keyboard_click_transient_noise_rejected_during_silence():
    fake_model = FakeSileroModel()
    vad = SileroVADDetector(sample_rate=16000, silence_cutoff_sec=1.0, min_speech_frames=3, model=fake_model)

    click_frame = _make_pcm_frame(amplitude=0.45, freq=1200.0)
    silence_frame = _make_pcm_frame(amplitude=0.0)

    # Single keyboard click (1 frame) followed by silence -> rejected
    vad.process_chunk(click_frame)
    assert vad.has_spoken is False
    vad.process_chunk(silence_frame)
    assert vad.has_spoken is False
    assert vad.consecutive_speech_frames == 0

    # Double click (2 frames) followed by silence -> rejected
    vad.process_chunk(click_frame)
    vad.process_chunk(click_frame)
    assert vad.has_spoken is False
    vad.process_chunk(silence_frame)
    assert vad.has_spoken is False
    assert len(vad.audio_buffer) == 0

    # Sustained speech (3 frames) -> accepted and first syllable preserved!
    for _ in range(3):
        vad.process_chunk(click_frame)
    assert vad.has_spoken is True
    assert len(vad.audio_buffer) == 3


def test_speech_barge_in_grace_period_trigger_and_audio_carryover():
    fake_model = FakeSileroModel()
    barge = BargeInController(
        vad_model=fake_model,
        aec=None,
        config_override={
            "barge_in_enabled": True,
            "barge_in_speech_threshold": 0.65,
            "barge_in_consecutive_frames": 5,
            "barge_in_min_rms": 0.03,
            "barge_in_grace_sec": 0.45,
        },
    )
    assert barge.device == "cpu"

    speech_frame = _make_pcm_frame(amplitude=0.35)
    silence_frame = _make_pcm_frame(amplitude=0.0)

    # During grace period (<0.45s) -> must NOT trigger
    for _ in range(8):
        trig, cap = barge.process_chunk(speech_frame, elapsed_playback_sec=0.20, in_game=False)
        assert not trig and cap is None

    # After grace period -> triggers on 5th consecutive sustained speech frame
    captured = None
    for idx in range(5):
        trig, cap = barge.process_chunk(speech_frame, elapsed_playback_sec=0.80, in_game=False)
        if idx < 4:
            assert not trig
        else:
            assert trig is True
            captured = cap

    assert captured is not None
    assert len(captured) >= 512 * 5

    # Carry captured barge-in audio straight into SileroVADDetector -> finishes cleanly after 1.0s silence
    vad = SileroVADDetector(sample_rate=16000, silence_cutoff_sec=1.0, model=FakeSileroModel())
    vad.seed_audio(captured, mark_spoken=True)
    assert vad.has_spoken is True

    completed = None
    for _ in range(vad.max_silence_frames + 2):
        done, audio = vad.process_chunk(silence_frame)
        if done:
            completed = audio
            break
    assert completed is not None
    assert len(completed) > len(captured)


def test_aec_skips_completely_in_gaming_mode_and_suppresses_echo():
    # 1. Verify AEC is completely skipped when Gaming Mode is active (Refinement #3)
    mock_aec = MagicMock()
    barge = BargeInController(vad_model=FakeSileroModel(), aec=mock_aec)

    tts_pcm = _make_pcm_frame(amplitude=0.4, n=1200, sr=24000)
    mic_pcm = _make_pcm_frame(amplitude=0.4, n=512, sr=16000)

    # Explicit in_game=True -> zero AEC calls, zero barge-in
    barge.feed_tts_reference(tts_pcm, source_rate=24000, in_game=True)
    for _ in range(6):
        trig, _ = barge.process_chunk(mic_pcm, elapsed_playback_sec=1.0, in_game=True)
        assert trig is False
    assert mock_aec.feed_reference_audio.call_count == 0
    assert mock_aec.cancel_echo_nlms.call_count == 0

    # VRAMAutoGovernor gaming mode active -> also skips AEC even if in_game=False passed
    gov = get_vram_governor()
    gov.set_override_mode("on", dry_run=True)
    barge.feed_tts_reference(tts_pcm, source_rate=24000, in_game=False)
    trig, _ = barge.process_chunk(mic_pcm, elapsed_playback_sec=1.0, in_game=False)
    assert trig is False
    assert mock_aec.feed_reference_audio.call_count == 0
    assert mock_aec.cancel_echo_nlms.call_count == 0
    gov.set_override_mode("off", dry_run=True)

    # 2. Normal mode: real NLMS AEC converges and suppresses pure echo so RMS drops below threshold
    real_aec = WASAPIAudioCapture(sample_rate=16000, chunk_size=512, dry_run=True)
    barge_aec = BargeInController(
        vad_model=FakeSileroModel(energy_threshold=0.04),
        aec=real_aec,
        config_override={"barge_in_min_rms": 0.04, "barge_in_consecutive_frames": 5},
    )
    # Prime NLMS weights with matching speaker reference + attenuated mic echo
    for _ in range(10):
        ref_16k = _make_pcm_frame(amplitude=0.30, freq=440.0, n=512, sr=16000)
        echo_mic = _make_pcm_frame(amplitude=0.15, freq=440.0, n=512, sr=16000)
        barge_aec.feed_tts_reference(ref_16k, source_rate=16000, in_game=False)
        barge_aec.process_chunk(echo_mic, elapsed_playback_sec=1.0, in_game=False)
    # After NLMS convergence, identical echo residual should stay suppressed
    ref_16k = _make_pcm_frame(amplitude=0.30, freq=440.0, n=512, sr=16000)
    echo_mic = _make_pcm_frame(amplitude=0.15, freq=440.0, n=512, sr=16000)
    barge_aec.feed_tts_reference(ref_16k, source_rate=16000, in_game=False)
    cleaned = real_aec.cancel_echo_nlms(echo_mic)
    orig_rms = float(np.sqrt(np.mean((np.frombuffer(echo_mic, dtype=np.int16).astype(np.float32) / 32768.0) ** 2)))
    clean_rms = float(np.sqrt(np.mean((np.frombuffer(cleaned, dtype=np.int16).astype(np.float32) / 32768.0) ** 2)))
    assert clean_rms < orig_rms * 0.5


def test_false_trigger_safeguard_auto_disables_after_3_in_30s_and_config_switch():
    now_holder = [1000.0]
    barge = BargeInController(
        vad_model=FakeSileroModel(),
        aec=None,
        config_override={
            "barge_in_enabled": True,
            "barge_in_false_trigger_limit": 3,
            "barge_in_false_trigger_window_sec": 30.0,
        },
        clock=lambda: now_holder[0],
    )

    assert barge.is_active() is True

    # Real utterances NEVER count as false triggers
    assert barge.record_barge_in_outcome("What time is it?") is None
    assert barge.record_barge_in_outcome("Pause Spotify") is None
    assert barge.is_active() is True

    # False trigger #1 at t=1000
    assert barge.record_barge_in_outcome("") is None
    assert barge.is_active() is True

    # False trigger #2 at t=1010
    now_holder[0] = 1010.0
    assert barge.record_barge_in_outcome("   ") is None
    assert barge.is_active() is True

    # Advance past 30s window from trigger #1 -> trigger #1 expires!
    now_holder[0] = 1035.0
    assert barge.record_barge_in_outcome(".") is None  # only 2 in window (1010, 1035)
    assert barge.is_active() is True

    # 3rd false trigger within 30s window (1010, 1035, 1038) -> AUTO-DISABLES for session!
    now_holder[0] = 1038.0
    notice = barge.record_barge_in_outcome("")
    assert notice is not None
    assert "3 false interruptions" in notice
    assert "30 seconds" in notice
    assert "Hey Libra" in notice
    assert barge.auto_disabled_for_session is True
    assert barge.is_active() is False

    # Subsequent speech chunks no longer trigger free-speech barge-in
    speech_frame = _make_pcm_frame(amplitude=0.40)
    for _ in range(8):
        trig, _ = barge.process_chunk(speech_frame, elapsed_playback_sec=1.0, in_game=False)
        assert trig is False

    # Config switch barge_in_enabled=False disables free-speech barge-in immediately
    barge_off = BargeInController(
        vad_model=FakeSileroModel(),
        config_override={"barge_in_enabled": False},
    )
    assert barge_off.is_active() is False
