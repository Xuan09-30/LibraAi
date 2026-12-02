# Changelog

All notable changes to Project Libra are documented in this file.

## [Unreleased] - Spotify Web API Playback, Natural-Language Routing & Full Codebase Audit

### Fixed
- **Voice & Natural-Language Routing (`core/llm.py`, `core/orchestrator.py`)**:
  - Fixed greedy `"search Spotify for ..."` regex that previously swallowed `"search Spotify for Daft Punk and play it"` as a read-only search.
  - Added contextual Spotify follow-up handling (e.g., `"yes it work, try again but this time with don toliver"`, `"switch to X"`, `"how about X"`), expanded natural-language music paraphrases (guarded against games/videos), upgraded Section 9 Ollama JSON router to dispatch `spotify_play`/`spotify_queue`/`spotify_pause`/`spotify_search`/`spotify_volume` with conversation context, and added `_intercept_hallucinated_tool_claim()` so chat mode can never pretend it queued/played music without calling the verified Spotify API.
  - Removed `"pause spotify"` from the `keybd_event` fast-path so it uses the official Spotify Web API, and excluded Spotify/connector/stateful actions from stale PreAct macro caching.
- **Official Spotify Web API Device Activation & Verification (`tools/spotify_agent.py`, `tools/connectors/spotify_connector.py`)**:
  - Added `GET /me/player/devices` discovery, automatic Spotify desktop launch + 15 s polling, PC-preferred `transfer_playback`, extended cold-start playback verification (`GET /me/player`, up to 6 checks × 0.5 s), `config.local.json` default with placeholder-keyring fallback, and removed Playwright Chromium Spotify fallback and `keybd_event` media simulation.
- **Desktop GUI Typed-Chat Deadlock Fix (`ui/gui.py`, `tests/test_gui_text_input.py`)**:
  - Replaced blocking `input_stream.read(512)` calls with non-blocking `get_read_available()` checks so stalled Windows audio streams can never freeze typed chat, fixed `UnboundLocalError` on `is_game_active`, restricted the Gaming Shield post-STT wake filter to voice only, and added dead-worker direct text fallback.
- **Full Codebase Security, Anti-Cheat & Auth Audit (`core/memory.py`, `web/server.py`, `tools/media_controller.py`, `ui/spotlight_bar.py`, `tools/free_utilities.py`)**:
  - Replaced broken `"REDACTED"` host-email literals with dynamic `get_configured_host_emails()` / `is_host_email()` loading from `config.local.json` / `config.json` / `LIBRA_ADMIN_EMAIL`.
  - Added Hard Rule 1 Gaming Mode blocks to `MediaController._send_virtual_key()` and `SpotlightBar` synthetic `SendInput`/`keybd_event`.
  - Eliminated Python 3.12 deprecation warnings (`ast.Num`, `datetime.datetime.utcnow()`).
- **Planning (`docs/PLANNING.md`)**: Documented the upcoming dedicated secondary Libra PC (hybrid native + isolated Chromium task routing) roadmap.

## [Unreleased] - Web App Connector Framework (Discord, WhatsApp, Spotify)

### Added
- **Generic Web App Connector Framework (`tools/connectors/base.py`, `tools/connectors/__init__.py`)**:
  - One connector = one file + one JSON schema registered in `ConnectorRegistry` and dynamically exposed in `SupervisorHub` (`local_desktop` only).
  - Isolated per-connector persistent Playwright profiles (`.libra_profiles/<connector>`, gitignored) with headed `first_run_login()` (Libra never sees passwords, 2FA, CAPTCHAs, or QR codes).
  - Centralized structure-based ARIA/role/label `SELECTORS` per connector + `health_check()` reporting exact broken selectors after UI updates; never guesses when a selector fails.
  - Strict JSON schema validation, Green/Amber risk tiers with spoken confirmation read-back bound to exact `(recipient, text)`, sliding-window send rate limiter (`max_sends_per_minute=3`), `<<<UNTRUSTED_EXTERNAL_DATA>>>` prompt-injection delimiter wrapping, automatic Gaming Mode disable, and local-only `logs/connector_actions.jsonl` audit log (never logging others' message contents).
- **Discord Web Connector (`tools/connectors/discord_connector.py`)**: `send_discord_message(contact, text)` via isolated Playwright `Ctrl+K` quick switcher with fuzzy contact matching and disambiguation, `discord_health_check`, `discord_login`.
- **WhatsApp Web Connector (`tools/connectors/whatsapp_connector.py`)**: `send_whatsapp_message(contact, text)` with QR login detection, fuzzy contact matching and disambiguation, `whatsapp_health_check`, `whatsapp_login`.
- **Spotify Connector (`tools/connectors/spotify_connector.py`) & Extended `tools/spotify_agent.py`**: Official Spotify Web API (`play`, `pause`, `search`, `queue`, `volume`) with OAuth credentials and token caching stored exclusively in Windows Credential Manager via `keyring` (`KeyringSpotifyCacheHandler`), plus isolated Playwright Web Player fallback when API is unavailable.
- **Natural-language voice routing (`core/llm.py`)**: Voice commands for Discord/WhatsApp messaging, spoken Amber confirmation (`confirm`/`cancel`), contact disambiguation, health checks, first-run login, and Spotify queue/volume/search.
- **Mocked-page test suite (`tests/test_web_connectors.py`)**: HTML-DOM-backed Playwright page tests for Discord, WhatsApp, and Spotify plus framework security/isolation tests.

### Security
- **Removed hardcoded Spotify Client ID & Client Secret** from `tools/spotify_agent.py` and migrated credential/token storage to `keyring`.
- Added `.libra_profiles/`, `.cache*`, and `*.cookies` to `.gitignore`.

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
