# Changelog

All notable changes to Project Libra are documented in this file.

## [Unreleased] - Phase 1: Gaming Mode (Zero-Stutter & Anti-Cheat Safe)

### Added
- **`config.json` `gaming_mode` configuration block**: Configurable `mode` (`auto`/`on`/`off`), `watched_processes` (`VALORANT-Win64-Shipping.exe`, `VALORANT.exe`, plus custom additions), `pre_game_processes` (`RiotClientServices.exe`), `cpu_model` (`qwen3:1.7b`), `cpu_model_keep_alive` (`0s` on-demand), `heavy_request_policy` (`defer`), `whisper_light_model` (`small`), `max_cpu_threads` (`2`), opt-in `allow_large_vram_bypass` (`false`), and `status_log_interval_sec`.
- **Pre-game launcher handling (`core/vram_governor.py`)**: Detects `RiotClientServices.exe` as pre-game only—unloads GPU Ollama models early without staying in light mode when no game is running.
- **Full GPU VRAM unloading & restore**: Dynamically inspects Ollama `/api/ps` and sends `keep_alive=0` to every loaded model by default (large-VRAM bypass is strictly opt-in).
- **Libra + Ollama process priority & CPU thread capping**: Lowers priority of both Libra and `ollama.exe` + runner processes to `BELOW_NORMAL` in gaming mode, caps CPU threads to `max_cpu_threads` (default `2`), and restores both automatically when the game exits.
- **CPU Light Mode switching for STT & TTS (`core/stt.py`, `core/kokoro_tts.py`, `core/tts.py`, `ui/gui.py`)**: Offloads CUDA Whisper (`large-v3-turbo`) to CPU `faster-whisper` (`small`/`int8`) and CUDA Kokoro to CPU Piper (`AdaptiveTTS`, with CPU Kokoro fallback), restoring CUDA models automatically after gaming.
- **Mid-inference game launch abort & deferral (`core/llm.py`)**: Cleanly aborts in-flight GPU inference when a game launches mid-request, unloads VRAM, and replies *"I'll handle that after your game."* with no crash; defers heavy routes (`deep_research`, `analyze_screen`) and routes light chat to on-demand CPU `qwen3:1.7b` (`num_gpu=0`, `keep_alive=0s`).
- **Voice commands & Host API**: Supports *"gaming mode on/off/auto"*, *"enable/disable game mode"*, enriched `GET /api/gaming/status` with live mode + Libra/Ollama VRAM & CPU status line, and `POST /api/gaming/mode`.
- **Automated Phase 1 test suite**: `tests/test_phase1_gaming_mode.py` covering all triggers, pre-game behavior, priority/thread limits, mid-inference abort, anti-cheat guards, and audio isolation.

### Changed
- **Hard Rule 1 / Anti-Cheat isolation**: Disabled `GetAsyncKeyState` polling (`ui/gui.py`, `core/dictation.py`), `pyautogui` & `uiautomation` (`tools/gui_control.py`, `core/spatial.py`), all screen capture (`core/model_manager.py`, `core/spatial.py`), and GPU embeddings (`core/memory.py`) while gaming mode is active.
- **`AudioDucker` (`core/audio_capture.py`)**: Never queries or mutates protected game audio sessions; wrapped all `psutil` process queries in `AccessDenied`-safe `try/except` guards.
- **`requirements.txt`**: Added `psutil>=5.9.0` and `piper-tts>=1.2.0`.
