# Project Libra — Continuous Master Roadmap

> **Last Updated:** 2026-12-24 **Target Pace:** \~2 hours / day (flexible—finish early and roll straight into the next day/milestone) **Hardware:** Windows 11 Pro (RTX 5060 Ti 16GB VRAM, 31.8GB RAM) · Ubuntu Server (`chenserver`, Tailscale `100.87.162.69`) · Raspberry Pi 4 (Lenovo Erazer K30 USB Mic + S2816 USB Speaker) · Main PC Webcam **Cloud Budget:** \$80 USD Google Cloud / Gemini credits (claimed in rolling \$10 / RM120 cycles) **Coding Harness:** Antigravity (`AGENTS.md` with curated `pstack` workflow rules)

---

## 1. Core Philosophy: Local-First Execution, Cloud-as-Observer/Coach

**Non-Negotiable Rule:** Local Ollama models remain Libra's **primary executor**. Libra must **never** become dependent on cloud APIs to function, because the \$80 USD credit is finite.

Instead, Gemini is wired strictly as an **Observer, Rescue Coach, and Trainer**:

1. **Local AI Always Goes First:** `qwen3:8b`, `qwen3:14b`, and `qwen2.5vl:7b` handle all everyday chat, routing, and Ubuntu Live steps.
2. **Gemini Observer (Triggered Only on Failure):** Gemini is called *only* when the local AI hits a `loop_warning`, `needs_help`, repeated timeout, or failed verification. Gemini inspects the screenshot + step trace, diagnoses *why* the local model got stuck, and injects a corrective hint so the local AI can finish the job.
3. **Permanent Knowledge Distillation (The "Training" Loop):** Whenever Gemini rescues a failed task—or during a weekly review of `logs/ubuntu_agent_audit.jsonl`—it distills the fix into:
   * A clean, semantic playbook in `assets/vault/ubuntu_skills/` (no raw `x,y` coords, no CAPTCHA skills)
   * A concise rule in `assets/LESSONS.md`
   * *Result:* Next time the same task runs, the local AI solves it **100% offline** using the learned skill/lesson. Even after the \$80 credit runs out, Libra keeps everything it learned.

---

## 2. Local Ollama Model Cleanup (16GB RTX 5060 Ti)

Keep only the models that have a distinct role in Libra's VRAM budget, and delete redundant/oversized ones to save disk space and prevent accidental VRAM thrashing:

| Model | Action | Role in Libra |
| :--- | :--- | :--- |
| `qwen3:8b` | **KEEP** | Primary daily driver (`fast_chat` + `heavy_research` thinking-mode fallback, \~6.4 GB VRAM @ 8192 ctx, 100% GPU co-resides with vision) |
| `qwen3:14b` | **DELETED** | Removed 2026-12-21 (`ollama rm qwen3:14b`); `heavy_research` updated to use `qwen3:8b` (`think=True`) |
| `qwen2.5vl:7b` | **KEEP** | Primary Ubuntu Live vision planner (`vision`, \~5.7 GB VRAM @ 8192 ctx, 100% GPU co-resides with `qwen3:8b`) |
| `qwen3:1.7b` | **KEEP** | CPU-only Gaming Mode fallback (`game_mode`, 0 GB VRAM) |
| `nomic-embed-text` | **KEEP** | Vector embeddings for `libra_memory.db` & `libra_rag.db` (\~320 MB VRAM) |
| `qwen2.5:1.5b` | **DELETED** | Removed 2026-12-21 (`ollama rm qwen2.5:1.5b`, redundant with `qwen3:1.7b`) |
| `gpt-oss:20b` | **DELETED** | Removed 2026-12-21 (`ollama rm gpt-oss:20b`, too large to co-reside on 16GB VRAM) |

*Ensure Windows user env vars are set for co-residency:* `OLLAMA_MAX_LOADED_MODELS=3`, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`.

---

## 3. Scope Decisions (Prioritize vs. Freeze vs. Skip)

* **Prioritize:** Local-first Ubuntu stability, Gemini Observer/Coach loop, Multi-user Web + Tailscale Tier 0 security, `Alt+Space` Spotlight fix, Pi 4 Voice/WoL node & 3-Tier Room-Scale Voice Architecture (Pi 4 → Ubuntu Sub-Brain → Windows Main Brain), Main PC Camera tool, `chenserver` Cockpit + Nginx Proxy Manager, Netflix-style ML Jellyfin automation.
* **Freeze (Do NOT touch or build on unless unblocked):** `core/mcp_client.py`, `core/idle_daemon.py`, `core/workspaces.py`, `tools/computer_use_agent.py`, `ui/floating_widget.py`, and `SkillForge` raw `exec()` (disabled until Phase 4 Docker sandboxing).
* **Skipped / Dropped:** Proxmox, AWS Amplify, `gemma4:26b-a4b`, `Magnitude`, `Strata`, `omp` (Oh My Pi — Antigravity is already the harness), `karpathy/nanochat`.

---

## 4. Execution Phases (Continuous — Roll Forward Anytime)

### Phase 1 (Week 1): Stabilize Local AI, Wire Gemini Observer/Coach & Lock Down Security

*Goal: Fix the Ubuntu Live local timeout/early-exit bugs, wire Gemini as Observer/Coach, port `pstack` into Antigravity, and secure Multi-User Web + Tailscale.*

* \[x\] **Day 1 (Done):** Redeployed `executor_server.py` (`v2.3`) to `chenserver`, cleaned `dir.txt` & `click_im_not_a_robot.md`, merged branch.
* \[x\] **Day 2 (Done) — Fix Local Ubuntu Loop + Cleanup Ollama Models**
  1. \[x\] Fixed Ollama `settings.models` back to `C:\Users\chenx\.ollama\models`, deleted stray empty `C:\Users\chenx\blobs` & `C:\Users\chenx\manifests`, deleted `qwen2.5:1.5b`, `gpt-oss:20b`, and `qwen3:14b`, updated `heavy_research` in `core/model_manager.py` to `qwen3:8b` (`think=True`), and verified `ollama ps` shows 100% GPU co-residency (`qwen3:8b` 6.4 GB + `qwen2.5vl:7b` 5.7 GB @ `ctx=8192`).
  2. \[x\] Fix the **early-exit bug** in `tools/ubuntu_autonomous_agent.py` so the loop terminates immediately when `goal_check.all_satisfied == True` (fixed post-step exclusion of `wait` from completion check, added pre-plan check for `step_num > 1` when no user steering overrides it, added `"browser"` to `_KNOWN_POST_CONDITION_APPS`; 82/82 pytest passed).
  3. \[x\] Tune the warm Ollama planner timeout (`tools/ubuntu_autonomous_agent.py` `20.0s -> 40.0s` and `core/model_manager.py` default `18.0s -> 40.0s` with existing streaming `cancel_event` cancellation) so local `qwen2.5vl:7b` stops false-timing out.
* \[x\] **Day 3 (Done) — Build the "Gemini Observer & Coach" Module**
  1. \[x\] Added `core/cloud_coach.py` using `google-genai` (`gemini-3.8-flash` default, configurable in `config.json` with `cloud_coach.enabled: false`), key lookup via OS keyring -> `config.local.json` -> `GEMINI_API_KEY`, and graceful offline fallback on missing key/SDK/quota/network errors.
  2. \[x\] Wired into `tools/ubuntu_autonomous_agent.py` strictly on failure (`needs_help`, `loop_warning`, or 2nd planner timeout): injects corrective hint for local Ollama and distills semantic playbooks (`assets/vault/ubuntu_skills/`) + concise rules (`assets/LESSONS.md`) on coached success while blocking raw `x,y` coordinates and CAPTCHA flows (50/50 pytest passed).
* \[x\] **Day 4 (Done) — Port `pstack` into Antigravity + Fix `Alt+Space`**
  1. \[x\] Port core `pstack` planning, TDD, and review rules into `AGENTS.md` (consolidated from redundant `.antigravity/rules.md`).
  2. \[x\] Fixed `ui/spotlight_bar.py`: reliable `Alt+Space` global hotkey + `AttachThreadInput` / `SetForegroundWindow` / `WM_CANCELMODE` focus & toggle handling, removed all UI-thread `time.sleep` calls (replaced with `QTimer.singleShot` / non-blocking Qt delay), fixed `HDESK` handle leak (`CloseDesktop` in `finally`), and stripped raw `<think>...</think>` (including multiline/unclosed) tags before UI render and paste (46/46 pytest passed).
* \[x\] **Day 5 (Done) — Fix the 7 Desktop↔Web Breaks**
  1. \[x\] Unified Google OAuth config keys (`google_oauth.*` + OS keyring) in `ui/views/settings_view.py` with legacy `web_server.google_client_id` read fallback.
  2. \[x\] Fixed Gaming Shield `set_manual_override` -> `set_override_mode` in `ui/gui.py` and Web Gaming modal/badge keys (`gaming_shield_active`, `gaming_lite_mode`, `active_game`) in `web/static/app.js`.
  3. \[x\] Fixed guest invite URL hash (`list_guest_tokens()` session raw-token cache + hashed-token guard), Bug Tracker schema alignment (`description`/`category`/`reporter` + `bug_history.json` archiving), live `guest_trial_toggled` signal wiring (`ui/gui.py` + `web/server.py`), and Ubuntu Live danger button `setProperty("danger", True)` styling (70/70 pytest passed).
* \[x\] **Day 6 (Done) — Tier 0 Security Part 1 (Ubuntu + Multi-Tenant Web)**
  1. \[x\] Locked `POST /apps/launch` to strict `GUI_APP_ALLOWLIST` + enforced global emergency-stop lock (`423 Locked` + `POST /tasks/emergency_stop/reset`) and Tailscale (`100.64.0.0/10`) / loopback startup bind check in `remote_node/executor_server.py` (S1–S3).
  2. \[x\] Verified exact-match host allowlist (no `startswith("chenxuanchuah")`) and removed `"REDACTED"` literals/defaults in `core/memory.py` (S4).
  3. \[x\] Fixed cross-tenant `facts.content` `IntegrityError` overwrite & `local_desktop` `client_scope` session leaks in `core/memory.py` (S5), disabled `SkillForge` raw `exec()` by default in `core/skill_forge.py` (S6), added WebSocket `Origin` validation on `/api/ws` and `/ws` in `web/server.py` (S7), and moved shared user/session state into request-scoped `TurnContext` (`core/turn_context.py`, `core/llm.py`, `web/server.py`) (S8; 89/89 pytest passed).
* \[x\] **Day 7 (Done) — Tier 0 Security Part 2 + Logs & Dictation**
  1. \[x\] Removed `localStorage` `libra_token` writes/reads in `web/static/app.js` and added `POST /api/auth/exchange-token` (`HttpOnly` `libra_auth` cookie) in `web/server.py` (S9–S10); restricted `/api/upload` and `/api/bridge/drop` to strict extension allowlists with 1MB streaming size-check & partial-file cleanup (S11); stopped logging plaintext OTPs in `core/email_auth.py` (S12); and removed loose substring process killing in `core/dispatcher.py` `close_app` (S15).
  2. \[x\] Added `RotatingFileHandler`-backed `RotatingRuntimeLogStream` (5MB, 3 backups) for `libra_runtime.log` in `ui/gui.py`, refactored `FolderWatchdog` to coalesce bursts onto a single resettable debounce timer with `cancel_all()` on stop + ignored-dir/cooldown guards in `core/folder_watchdog.py`, fixed Win64 `INPUT` struct sizing (40 bytes) & UTF-16 surrogate handling in `core/dictation.py`, and implemented `KokoroTTS.speak()` + `core/briefing.py` TTS fallback (119/119 pytest passed).

---

### Phase 2 (Week 2): Raspberry Pi 4 Voice Edge Node + Main PC Camera

*Goal: Speak to your Pi 4 to wake your PC via WoL, forward voice commands to Libra, and add on-demand PC webcam vision.*

* \[x\] **Day 8 (Done) — Pi 4 Audio, Wake-Word Service & Voice Lock:** Added Pi 4 mic/speaker level checker (`pi_node/audio_check.py`), headless `openWakeWord` systemd service (`pi_node/wakeword_service.py`, `pi_node/libra-wakeword.service`, `pi_node/requirements-pi.txt`), shared `Hey_Libra.onnx` + `Hey_Libra_verifier.pkl` speaker voice-lock loader (`core/wakeword_loader.py` wired into both `ui/gui.py` and `pi_node/wakeword_service.py`), and interactive/atomic `custom_verifier_model` training CLI (`scripts/train_voice_verifier.py`; 104/104 pytest passed).
* \[x\] **Day 9 (Done) — Voice → Wake-on-LAN ("Open My Desktop"):** Added UDP Wake-on-LAN magic packet sender & local speaker confirmation (`pi_node/wol.py`), lightweight non-blocking local intent handler (`pi_node/intent_handler.py`) wired into `pi_node/wakeword_service.py`'s `on_wake(WakeEvent)` hook (+ `--test-wol` CLI check), and `pi_node` config defaults in `config.json` (130/130 pytest passed).
* \[x\] **Day 10 (Done) — Pi 4 → PC Handoff & Readiness Poll:** Added Tailscale PC handoff client (`pi_node/pc_handoff.py`) with `/api/health` readiness polling, in-memory WAV packaging, and `/api/voice` utterance forwarding; wired non-blocking post-WoL readiness announcement (*"Desktop is ready."*) and awake-PC voice forwarding into `pi_node/intent_handler.py` (+ `--check-pc` CLI flag in `pi_node/wakeword_service.py`; 136/136 pytest passed).
* \[x\] **Day 11 (Done) — Pi 4 Offline Fallback (PC Asleep):** Added opt-in Gemini Flash offline fallback (`pi_node/offline_fallback.py`, supporting Vertex AI & AI Studio plus direct WAV audio + text Q&A, with clean quota-exhausted/offline spoken notices) wired into `pi_node/intent_handler.py` strictly when the PC is asleep (`pc_offline`), updated `pi_node/requirements-pi.txt` & `pi_node/README.md` for one-shot Days 8–11 Pi 4 deployment, and added `--test-offline` CLI check (140/140 pytest passed).
* \[x\] **Day 11b (Done) — Pi 4 Hardware Audio, Kokoro Dynamic Timeout, `pi_node` Scope & Wake Arbitration (`5a0e6dd`):**
  1. \[x\] Locked `/etc/asound.conf` to Lenovo Erazer K30 (`dsnoop` capture) + `S2816` USB speaker playback.
  2. \[x\] Replaced hardcoded 30s `aplay` timeout in `pi_node/intent_handler.py` with dynamic WAV-duration timeout (`max(60.0, dur + 15.0)`) and disabled `espeak-ng` fallback on `TimeoutExpired`.
  3. \[x\] Unblocked trusted `X-Libra-Client: pi_node` + Host Bearer token requests in `web/server.py` (`client_scope = "local_desktop"`) so desktop tools (e.g., `Open Notepad`) work through Tailscale Funnel while keeping public web requests sandboxed.
  4. \[x\] Added `core/wake_arbitrator.py` wired into `ui/gui.py` and `web/server.py` so desk-distance wake words suppress duplicate Pi 4 replies (`ignored_duplicate`, 5s cooldown; 88/88 pytest passed).
* \[x\] **Day 12 (Done) — Main PC Camera Tool (Local-First):** Added opt-in `camera_snapshot` tool (`tools/camera_tool.py`, `tools/__init__.py`) using lazy `opencv-python` capture with warmup-frame discard, `finally:` `VideoCapture.release()` + temp snapshot cleanup (`assets/camera_cache`), `camera.enabled` toggle in `config.json`, `local_desktop` scope enforcement (`core/orchestrator.py` + `core/llm.py` `# 8.9.1 CAMERA SNAPSHOT`), and local-first `qwen2.5vl:7b` analysis with explicit-only `CloudCoach` Gemini escalation.
* \[x\] **Day 13 (Done) — Weekly Gemini Coach Audit Script:** Added standalone CLI `scripts/weekly_coach_audit.py` to parse `logs/ubuntu_agent_audit.jsonl` over configurable `--days` windows, group failure/loop/timeout clusters, redact secrets/tokens and raw `x,y` coordinates, write `logs/weekly_audit_report_<date>.md`, optionally propose rules via `CloudCoach` (with `--offline`/quota graceful fallback), and deduplicate `--apply` updates into `assets/LESSONS.md` without modifying `assets/vault/ubuntu_skills/`.
* \[ \] **Day 14 — End-to-End Integration + Credit Check:** Test Pi 4 → WoL → Libra → Camera flow; claim your next \$10 credit if your RM120 hold has cleared.

---

### Phase 2B (Room-Scale JARVIS Upgrade): 3-Tier Voice Brain & Bedside Automation

*Goal: Evolve Pi 4 + Ubuntu (`chenserver`) + Windows PC into a seamless 3-tier room-scale assistant that works from bed whether your Windows PC is awake, asleep, or shut down.*

* \[x\] **Milestone 2B.1 (Done) — Polish Bedside-Awake Routing (PC Awake, Far from Desk Mic) & Gaming Shield Guard:**
  1. \[x\] Verified `POST /api/voice` with `X-Libra-Client: pi_node` returns `audio_base64` only (never plays on Windows PC speakers), added `pi_node.suppress_during_gaming_shield` (`ignored_gaming_mode` + `tts_unavailable` flag), and added low-confidence Whisper noise-transcript suppression (`score < 0.65`).
  2. \[x\] Made desk vs. bed wake thresholds independently configurable (`wakeword.desktop_detection_threshold = 0.68` in `ui/gui.py`, `pi_node.wakeword_threshold = 0.50` in `pi_node/wakeword_service.py`).
* \[ \] **Milestone 2B.2 — "Wake-and-Queue" for Offline/Asleep PC Commands:**
  1. \[ \] Enable BIOS Wake-on-PCI-E/PME and disable Windows Fast Startup so WoL wakes from full cold shutdown as well as Sleep (manual BIOS/Windows hardware step).
  2. \[x\] Implemented deduped Wake-and-Queue in `pi_node/intent_handler.py` & `pi_node/pc_handoff.py`: announces wake, sends WoL, polls `/api/health` (2s interval, 60s timeout), and automatically replays the saved WAV utterance to `/api/voice` with Kokoro playback once online.
* \[x\] **Milestone 2B.3 (Done) — Ubuntu Sub-Brain (`chenserver`) + Piper TTS + Fast-Path Weather:**
  1. \[x\] Added Piper TTS priority chain (`piper_http_url` → local `piper` CLI → `espeak-ng` last resort) in `pi_node/wol.py` & `pi_node/requirements-pi.txt`, plus Tailscale-bound `remote_node/sub_brain.py` (`GET /subbrain/health`, `POST /subbrain/voice`) and 3-tier routing (Windows PC `0.5s` → Ubuntu Sub-Brain `1.0s` → Offline Fallback).
  2. \[x\] Added `SIMPLE_QA` / `REQUIRES_DESKTOP` / `NEEDS_MAIN_BRAIN` complexity classification in `remote_node/sub_brain.py`.
  3. \[x\] Added fast-path Open-Meteo weather/time shortcut (`fetch_fast_weather` in `pi_node/pc_handoff.py`, wired into `remote_node/sub_brain.py` and `"good morning"` macro).
* \[ \] **Milestone 2B.4 — Bedside Macros & Speaker Voice Lock:**
  1. \[x\] Added **"good night"** (calls trusted `pi_node`-only `POST /api/system/sleep` on Windows + lowers Pi ALSA volume to 25%) and **"good morning"** (sends WoL + speaks fast Open-Meteo KL weather forecast) macros in `pi_node/intent_handler.py` & `web/server.py` (96/96 pytest passed).
  2. \[ \] Train and deploy `Hey_Libra_verifier.pkl` (`voice_lock=True`) via `scripts/train_voice_verifier.py` on live voice clips (manual recording step; loader & startup guidance ready in `pi_node/wakeword_service.py`).

---

### Phase 3 (Week 3): Ubuntu Server Admin + Netflix-Style ML Jellyfin Automation

*Goal: Clean up `chenserver` routing/monitoring and build your ML-curated, storage-smart Jellyfin pipeline.*

* \[ \] **Day 15 — Verify Nginx Proxy Manager + Install Cockpit:** Check if Nginx Proxy Manager is already running in Docker on `chenserver` (or deploy it) to route Jellyfin, Immich, and Cockpit cleanly; install **Cockpit** (`sudo apt install cockpit`, port `9090`).
* \[ \] **Day 16 — Netflix-Style Jellyfin UI:** Apply a Netflix-style skin (e.g., **Jellyflix** or **ElegantFin** CSS + Home Screen Sections) and deploy **Jellyseerr** (or a lightweight custom companion UI) for browsing trending/recommended titles.
* \[ \] **Day 17 — Watch-History Collector & ML Recommender:** Build a Python job on `chenserver` that pulls Jellyfin watch history via API, enriches titles with TMDB/AniList metadata, and computes cosine-similarity recommendations + weekly trending anime/movies in SQLite.
* \[ \] **Day 18 — Auto-Fetcher & New-Episode Scheduler:** Schedule a fetcher (cron/systemd timer + `aria2c`) that grabs new episodes for active shows + top ML picks, names them cleanly for Jellyfin, and triggers a library scan.
* \[ \] **Day 19 — 30-Day Auto-Evict Storage Janitor:** Build a storage daemon: once a show/movie is **Watched** and untouched for **30 days** (or disk hits 80%), delete the heavy video file while preserving the folder, `.nfo` metadata, poster thumbnail, and a `.strm` placeholder.
* \[ \] **Day 20 — "Click Thumbnail to Re-Download" Endpoint:** Point `.strm` placeholders to a tiny FastAPI endpoint on `chenserver`: clicking a cleared thumbnail queues an instant re-download, plays a short *"Downloading now..."* clip, and swaps the real file back in automatically.
* \[ \] **Day 21 — Full Jellyfin Lifecycle Test:** Dry-run watch → ML recommendation → 30-day eviction → click-to-redownload and tune disk thresholds.

---

### Phase 4 (Week 4): Performance, Docker Sandboxing & Homelab Polish

*Goal: Eliminate Libra's threading/SQLite bottlenecks, wire Docker sandboxing, and add homelab monitoring.*

* \[x\] **Day 22 (Done) — SQLite WAL Pool & Thread Safety:** Added thread-local SQLite WAL connection pooling (`core/sqlite_pool.py`) with unified `WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, and `cache_size=-8000` across `core/memory.py`, `core/scheduler.py`, and `core/habit_learner.py`, plus `RLock` serialization around CUDA `KokoroTTS` inference in `core/kokoro_tts.py`.
* \[ \] **Day 23 — UI Responsiveness & Mobile PWA:** Move `RemoteNodeController` calls off the Qt main thread, pause the Three.js orb when hidden, and fix Mobile PWA tap targets (`>=44px`) + safe-area insets.
* \[ \] **Day 24 — Clean Pytest + GitHub Actions CI:** Isolate `test_m6_autonomous_vision_learning.py` from live audit logs, split unit vs. GUI pytest runs, pin `requirements.txt`, and add a GitHub Actions workflow.
* \[ \] **Day 25 — Pi 4 Homelab Monitor (Uptime Kuma):** Deploy **Uptime Kuma** on the Pi 4 to monitor `chenserver`, Windows PC, Jellyfin, Immich, and Libra Web; verify Pi-hole + Tailscale routing.
* \[ \] **Day 26 — Wire `SkillForge` to Docker Sandbox:** Connect `core/skill_forge.py` to the hardened `Dockerfile.sandbox` runner in `tools/repl_runner.py` so LLM-generated skills can be safely re-enabled.
* \[ \] **Day 27 — Full System Stress Test:** Run the complete loop offline (local Ollama only) and with Gemini Coach enabled: Pi 4 voice → WoL → Libra Desktop (`Alt+Space` + Ubuntu Live + Camera) → Libra Web on phone → Jellyfin Netflix UI.
* \[ \] **Day 28 — Billing Check & Next-Phase Planning:** Review Google Cloud Billing usage, claim next \$10 credit if ready, and promote top items from Section 5 into Phase 5.

---

## 5. Issues & Continuous Backlog (Post-Month 1 / Discovered Bugs)

*Log newly discovered bugs, regressions, or future ideas here so they never derail the active task.*

### Discovered Issues

* **2026-12-21 — \[RESOLVED\] Ollama Server `OLLAMA_MODELS` Misconfigured (`C:\Users\chenx`):** `%LOCALAPPDATA%\Ollama\db.sqlite` had `settings.models = 'C:\Users\chenx'`, causing `ollama list` and `GET /api/tags` to return empty and creating empty `C:\Users\chenx\blobs` & `C:\Users\chenx\manifests`. Updated `settings.models` to `C:\Users\chenx\.ollama\models`, removed the empty stray folders, and verified all remaining models load at 100% GPU.
* **2026-12-24 — \[RESOLVED\] Pi 4 Kokoro 30s Cutoff, `pi_node` Sandbox Block & Dual-Mic Collisions (`5a0e6dd`):** Fixed hardcoded 30s `aplay` timeout in `pi_node/intent_handler.py` (now dynamic from WAV duration with no `espeak-ng` fallback on timeout), whitelisted `X-Libra-Client: pi_node` + Host Bearer token in `web/server.py` for local desktop tool execution, and added `core/wake_arbitrator.py` to suppress duplicate Pi replies when the Windows desk mic triggers.
* **2026-12-26 — \[RESOLVED\] Pi 4 Live Voice Bugs (`"open Spotify"`, `"good night"`, `"good morning"`, `S2816` ALSA):** Fixed `"open Spotify"` desktop-launch routing in `core/command_normalizer.py` & `core/llm.py` (`8.2B`/`8.12.5`) with credential-less `open_app("spotify")` fallback; added awake-PC `"good night"` fast-path in `web/server.py` (3.5s delayed Windows sleep + `pi_action.set_volume_pct=25` applied after Kokoro playback in `pi_node/pc_handoff.py` & `pi_node/intent_handler.py`); completed awake/asleep `"good morning"` flows (fast Open-Meteo KL weather, `pi_node.morning_volume_pct=75`, `pi_node.morning_app` + trusted `POST /api/apps/launch`); and replaced hardcoded `Master` mixer assumption in `pi_node/wol.py` with dynamic `amixer -c S2816 scontrols` playback-control discovery.

### Future Phases / Ideas

* \[ \] **Unified Decision Router (Model + Skill Selection):** Replace fragile branches of `core/llm.py`'s regex cascade with a single \~300 ms pre-run decision call (`nomic-embed-text` top-K pre-filter + single structured JSON call on `qwen3:1.7b`/`qwen3:8b` using prompt + active window context) to pick both task difficulty (`qwen3:8b` vs `qwen3:14b` vs `qwen2.5vl:7b`) and the right skill/tool. Benchmark against a 20+ case trap/implicit test suite before swapping over.
* \[ \] **Split Libra's Monolith Files:** Break up oversized modules into smaller, testable units after Phase 4 CI is green.
* \[ \] **Revisit Frozen Modules:** Re-evaluate `core/mcp_client.py`, `core/idle_daemon.py`, `core/workspaces.py`, `tools/computer_use_agent.py`, and `ui/floating_widget.py` once core stability and security are locked in.

---

## 6. Rules for Antigravity on This Roadmap

1. **Flexible Pacing:** Focus on the active item first. If it finishes early and tests pass, rolling straight into the next day/milestone is allowed.
2. **Verify Before Checking Off:** Run relevant `pytest` suites or live checks before marking any item `[x]`.
3. **Capture Issues Inline:** If a bug or blocker surfaces outside the active item, add it under **Section 5 (Discovered Issues)** instead of silently ignoring it or derailing the current diff.