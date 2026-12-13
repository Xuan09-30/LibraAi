# Project Libra — Roadmap & Upcoming Planning List

This document tracks Project Libra's active roadmap, pending feature branches, and upcoming hardware/architecture projects.

---

## Upcoming Hardware Project (In Planning — Hardware Not Yet Acquired)

### Dedicated Secondary PC / Distributed Libra Execution Node (Hybrid Native + Chromium)
**Status:** Planned (waiting for second PC / CPU hardware arrival; design to be finalized before implementation)

**Goal:**
Offload Project Libra's heavy background automation, AI orchestration, and browser/web-app connectors onto a dedicated second PC while keeping the main gaming/workstation PC completely clean and stutter-free.

**Planned Execution Modes (Task-Aware Hybrid Routing):**
Depending on the task type, Libra will dynamically choose the right execution surface:
1. **Dedicated Secondary PC (Native OS / Local Runtime):**
   - Runs background inference, scheduled jobs, memory indexing, continuous web research, Discord/WhatsApp connectors, file/data workflows, and always-on services with **zero CPU/RAM/VRAM impact on the main gaming PC** and **zero anti-cheat conflict** (completely physically isolated from Vanguard / protected games).
2. **Isolated Chromium (Playwright Profile) — On Secondary PC or Main PC:**
   - Handles web-app sessions (Discord Web, WhatsApp Web, interactive web research, dashboards) inside dedicated persistent Playwright profiles without ever touching the user's real browser or real mouse/keyboard.
3. **Hybrid Task Routing (Main PC ↔ Secondary PC Bridge):**
   - **Gaming PC (Lightweight Client / Voice Edge):** Mic/wake-word/VAD/TTS + local OS-only actions (Spotify desktop Connect device, local apps, local files when not gaming).
   - **Secondary Libra PC (Brain + Automation Node):** Runs LLM routing, heavy reasoning, web connectors, background watchers, and Playwright Chromium automation over LAN / Tailscale with authenticated mutual TLS or scoped bearer tokens.
   - **Automatic Routing Policy:**
     - Needs main-PC local app / hardware audio → route to Main PC agent (blocked during Gaming Mode).
     - Web automation / messaging / research / background jobs / heavy LLM → route to Secondary PC (native or isolated Chromium depending on task).
     - Main PC in Gaming Mode → Secondary PC keeps full intelligence, messaging, research, and Chromium automation online without touching a single cycle on the gaming rig.

**Design Questions to Finalize When Hardware Arrives:**
- Exact CPU/RAM/GPU specs of the second PC (whether Ollama/Whisper/Kokoro stay on RTX 5060 Ti main PC or split across both machines).
- Network transport (LAN direct vs. Tailscale MagicDNS) and failover behavior if the secondary PC is asleep/offline.
- Shared SQLite/Obsidian memory synchronization strategy (single source of truth on the always-on node vs. periodic sync).
- Remote execution permission tiers (Green/Amber/Red) enforced consistently across both nodes.

---

## Active Engineering Roadmap

| Phase / Track | Description | Branch / Status |
|---|---|---|
| **Phase 1** | Zero-Stutter Gaming Mode (VRAM unload, CPU light mode, priority caps, anti-cheat isolation) | Merged on `master` |
| **Web Connectors** | Generic Web App Connector Framework (Discord, WhatsApp, Spotify) | Merged on `master` |
| **Phase 2** | Silero VAD (`1.0s` cutoff) + Speech Barge-In + AEC + 3-in-30s false-trigger safeguard | Ready for manual test on `phase2-vad-test` (not yet merged to `master`) |
| **Spotify & NL Routing Fix** | Official Spotify Web API device activation + cold-start verification + contextual follow-ups + LLM JSON tool-router + anti-hallucination guard + GUI non-blocking text input | Ready for manual test on `fix/spotify-api-playback` (not yet merged to `master`) |
| **Phase 3–6** | Upcoming autonomy, memory, and distributed multi-PC execution milestones | Planned |
