import os
import sys
import time
import ctypes
from ctypes import wintypes
import threading
import collections
from typing import Optional, Callable, Any

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.text_cleaner import clean_for_dictation, DictationCleaner

try:
    import pyaudio
    PYAUDIO_AVAILABLE = True
except ImportError:
    pyaudio = None
    PYAUDIO_AVAILABLE = False

KEYBOARD_AVAILABLE = False

VK_RCONTROL = 0xA3
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
VK_RETURN = 0x0D


ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", INPUT_UNION),
    ]


def type_unicode_text(text: str):
    """
    Types unicode text directly into the active cursor position using Win32 SendInput.
    Handles newlines as VK_RETURN and full UTF-16 unicode code units (including surrogate pairs)
    with proper Win64 INPUT struct sizing (40 bytes on x64) without clipboard pollution.
    """
    if not text or sys.platform != "win32":
        return

    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    inputs = []

    for char in text:
        if char == "\r":
            continue
        if char == "\n":
            # VK_RETURN key down
            inp_down = INPUT(type=INPUT_KEYBOARD)
            inp_down.u.ki = KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
            # VK_RETURN key up
            inp_up = INPUT(type=INPUT_KEYBOARD)
            inp_up.u.ki = KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            inputs.extend([inp_down, inp_up])
        else:
            utf16_bytes = char.encode("utf-16-le")
            for idx in range(0, len(utf16_bytes), 2):
                code_unit = int.from_bytes(utf16_bytes[idx:idx + 2], "little")
                # Unicode key down
                inp_down = INPUT(type=INPUT_KEYBOARD)
                inp_down.u.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
                # Unicode key up
                inp_up = INPUT(type=INPUT_KEYBOARD)
                inp_up.u.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
                inputs.extend([inp_down, inp_up])

    if inputs:
        n_inputs = len(inputs)
        input_array = (INPUT * n_inputs)(*inputs)
        user32.SendInput(n_inputs, input_array, ctypes.sizeof(INPUT))


class WhisperDictationController:
    """
    Context-Aware Voice Typing Engine (v11.0 / Phase 11).
    Monitors global press-and-hold on VK_RCONTROL (Right Control).
    Streams 16kHz mono audio into an in-memory ring buffer (zero disk writes).
    On release, transcribes with faster-whisper, cleans with technical heuristics,
    and injects text into the foreground application via Win32 SendInput.
    """

    def __init__(
        self,
        stt_engine: Optional[Any] = None,
        sample_rate: int = 16000,
        chunk_size: int = 1024,
        on_state_change: Optional[Callable[[bool], None]] = None
    ):
        self.stt = stt_engine
        self.sample_rate = sample_rate
        self.chunk_size = chunk_size
        self.on_state_change = on_state_change

        self._running = False
        self._paused_for_anticheat = False
        self._is_recording = False
        self._audio_buffer = bytearray()
        self._thread: Optional[threading.Thread] = None
        self._mic_stream = None
        self._pa: Optional[pyaudio.PyAudio] = None
        self._lock = threading.Lock()

    def set_stt(self, stt_engine: Any):
        self.stt = stt_engine

    def start(self):
        """Starts the background VK_RCONTROL polling daemon thread & universal hotkey."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="DictationHookWorker")
        self._thread.start()
        print("[Dictation] Whisper Dictation Mode online (Hold Right Control or press Ctrl + Alt + D to dictate).")

    def stop(self):
        """Stops the daemon thread."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._cleanup_audio()

    def toggle_dictation(self):
        """Universal toggle for dictation (Ctrl + Alt + D)."""
        if self._paused_for_anticheat:
            return
        if not self._is_recording:
            print("[Dictation] Recording started via [Ctrl + Alt + D]...")
            self._on_key_down()
        else:
            print("[Dictation] Recording finished via [Ctrl + Alt + D]. Transcribing...")
            self._on_key_up()



    def pause(self):
        """Pauses dictation during gaming/anti-cheat."""
        self._paused_for_anticheat = True
        if self._is_recording:
            self._on_key_up()

    def resume(self):
        """Resumes dictation after gaming ends."""
        self._paused_for_anticheat = False

    def _cleanup_audio(self):
        try:
            if self._mic_stream:
                self._mic_stream.stop_stream()
                self._mic_stream.close()
                self._mic_stream = None
        except Exception:
            pass
        try:
            if self._pa:
                self._pa.terminate()
                self._pa = None
        except Exception:
            pass

    def _init_mic(self) -> bool:
        if not PYAUDIO_AVAILABLE:
            return False
        try:
            if not self._pa:
                self._pa = pyaudio.PyAudio()
            if not self._mic_stream:
                self._mic_stream = self._pa.open(
                    format=pyaudio.paInt16,
                    channels=1,
                    rate=self.sample_rate,
                    input=True,
                    frames_per_buffer=self.chunk_size
                )
            return True
        except Exception as e:
            print(f"[Dictation Mic Init Error]: {e}")
            return False

    def _poll_loop(self):
        if sys.platform != "win32":
            return

        user32 = ctypes.windll.user32
        was_pressed = False
        was_cad_pressed = False
        last_ac_check = 0.0

        while self._running:
            now_t = time.time()
            if now_t - last_ac_check > 1.0:
                last_ac_check = now_t
                try:
                    from core.vram_governor import get_vram_governor
                    if get_vram_governor().is_gaming_lite_mode():
                        self._paused_for_anticheat = True
                    else:
                        self._paused_for_anticheat = False
                except Exception:
                    pass

            if self._paused_for_anticheat:
                was_pressed = False
                time.sleep(0.5)
                continue

            try:
                from core.vram_governor import get_vram_governor
                if get_vram_governor().is_gaming_lite_mode():
                    self._paused_for_anticheat = True
                    was_pressed = False
                    time.sleep(0.5)
                    continue
            except Exception:
                pass

            # Check if VK_RCONTROL (0xA3) is pressed down (high bit set)
            state = user32.GetAsyncKeyState(VK_RCONTROL)
            is_pressed = bool(state & 0x8000)

            if is_pressed and not was_pressed:
                # Key down -> Start recording
                was_pressed = True
                self._on_key_down()

            elif not is_pressed and was_pressed:
                # Key up -> Stop recording and transcribe
                was_pressed = False
                self._on_key_up()

            # Universal toggle for dictation (Ctrl + Alt + D) via non-hook GetAsyncKeyState
            ctrl_down = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
            alt_down = bool(user32.GetAsyncKeyState(0x12) & 0x8000)
            d_down = bool(user32.GetAsyncKeyState(0x44) & 0x8000)
            cad_pressed = ctrl_down and alt_down and d_down

            if cad_pressed and not was_cad_pressed:
                was_cad_pressed = True
                self.toggle_dictation()
            elif not cad_pressed and was_cad_pressed:
                was_cad_pressed = False

            if was_pressed and self._is_recording:
                # Capture chunk
                try:
                    if self._mic_stream and self._mic_stream.is_active():
                        data = self._mic_stream.read(self.chunk_size, exception_on_overflow=False)
                        with self._lock:
                            self._audio_buffer.extend(data)
                except Exception:
                    pass

            time.sleep(0.015)  # 15ms polling interval

    def _on_key_down(self):
        if not self._init_mic():
            return
        with self._lock:
            self._audio_buffer.clear()
            self._is_recording = True
        if self.on_state_change:
            try:
                self.on_state_change(True)
            except Exception:
                pass

    def _on_key_up(self):
        if not self._is_recording:
            return
        with self._lock:
            self._is_recording = False
            raw_pcm = bytes(self._audio_buffer)
            self._audio_buffer.clear()

        if self.on_state_change:
            try:
                self.on_state_change(False)
            except Exception:
                pass

        # Minimum length threshold: ~0.3s of audio (4800 samples = 9600 bytes)
        if len(raw_pcm) < 9600:
            return

        # Run transcription in a quick worker thread so we don't block polling
        threading.Thread(target=self._process_and_type, args=(raw_pcm,), daemon=True).start()

    def _process_and_type(self, raw_pcm: bytes):
        try:
            if not self.stt:
                # Lazy load STT if not passed
                from core.stt import SpeechToText
                self.stt = SpeechToText()

            raw_text = self.stt.transcribe(raw_pcm)
            if not raw_text or not raw_text.strip():
                return

            cleaned = clean_for_dictation(raw_text)
            if not cleaned:
                return

            print(f"[Dictation] Transcribed: '{raw_text}' -> Formatted: '{cleaned}'")
            # Inject directly into cursor
            type_unicode_text(cleaned)
        except Exception as e:
            print(f"[Dictation Transcription Error]: {e}")


# Singleton accessor
_dictation_instance: Optional[WhisperDictationController] = None

def get_dictation_controller(stt_engine: Optional[Any] = None) -> WhisperDictationController:
    global _dictation_instance
    if _dictation_instance is None:
        _dictation_instance = WhisperDictationController(stt_engine=stt_engine)
    elif stt_engine is not None and _dictation_instance.stt is None:
        _dictation_instance.set_stt(stt_engine)
    return _dictation_instance
