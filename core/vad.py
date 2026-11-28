import collections
import numpy as np
import torch


class SileroVADDetector:
    def __init__(
        self,
        sample_rate: int = 16000,
        silence_cutoff_sec: float = 1.5,
        speech_threshold: float = 0.48,
        sustain_threshold: float = 0.30,
        pre_speech_frames: int = 10,
    ):
        self.sample_rate = sample_rate
        self.silence_cutoff_sec = silence_cutoff_sec
        self.speech_threshold = speech_threshold
        self.sustain_threshold = sustain_threshold
        self.pre_speech_frames = pre_speech_frames

        # 512 samples at 16kHz = 32ms per frame
        self.frame_samples = 512
        self.max_silence_frames = max(
            1, int(silence_cutoff_sec / (self.frame_samples / self.sample_rate))
        )

        # Load ONNX-optimized Silero VAD
        self.model, _ = torch.hub.load(
            repo_or_dir="snakers4/silero-vad",
            model="silero_vad",
            onnx=True,
            trust_repo=True
        )
        self.last_prob: float = 0.0
        self.reset()

    def reset(self):
        self.consecutive_silence = 0
        self.has_spoken = False
        self.audio_buffer = []
        self.pre_buffer = collections.deque(maxlen=self.pre_speech_frames)
        self.last_prob = 0.0
        if hasattr(self.model, "reset_states"):
            try:
                self.model.reset_states()
            except Exception:
                pass

    def process_chunk(self, pcm_16k_int16: bytes) -> tuple[bool, np.ndarray | None]:
        """
        Accepts 512 samples of 16-bit mono PCM.
        Uses hysteresis + a short pre-speech ring buffer so leading consonants
        are preserved and natural <1s pauses never clip mid-sentence.
        Returns: (is_utterance_complete, full_audio_float32_or_None)
        """
        chunk = np.frombuffer(pcm_16k_int16, dtype=np.int16).astype(np.float32) / 32768.0
        tensor = torch.from_numpy(chunk)

        # Silero VAD forward pass
        speech_prob = float(self.model(tensor, self.sample_rate).item())
        self.last_prob = speech_prob

        threshold = self.sustain_threshold if self.has_spoken else self.speech_threshold
        is_speech = speech_prob >= threshold

        if is_speech:
            if not self.has_spoken:
                self.has_spoken = True
                if self.pre_buffer:
                    self.audio_buffer.extend(self.pre_buffer)
                    self.pre_buffer.clear()
            self.consecutive_silence = 0
            self.audio_buffer.append(chunk)
            return False, None

        if self.has_spoken:
            self.consecutive_silence += 1
            self.audio_buffer.append(chunk)

            if self.consecutive_silence >= self.max_silence_frames:
                full_audio = np.concatenate(self.audio_buffer, axis=0)
                self.reset()
                return True, full_audio
        else:
            self.pre_buffer.append(chunk)

        return False, None
