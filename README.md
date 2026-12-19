# Project Libra // Cybernetic Local AI Assistant & Remote Web Agent

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-009688.svg)](https://fastapi.tiangolo.com)
[![PyQt6](https://img.shields.io/badge/PyQt6-GUI-41CD52.svg)](https://riverbankcomputing.com/software/pyqt/)
[![Design Tokens](https://img.shields.io/badge/Design_Tokens-Cybernetic-00f0ff.svg)](docs/DESIGN.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Project Libra** is an ambient, dual-surface cognitive assistant designed for seamless local PC control and encrypted remote web/PWA access. It unifies a local desktop GUI (PyQt6 with interactive WebGL 3D Orb) and a mobile-first Progressive Web App (FastAPI + CSS Tokens) powered by local LLM inference, neural TTS voice synthesis, and persistent SQLite FTS5 memory.

---

## 📸 Interface & Responsive Design Showcase

Project Libra features a unified cybernetic design system with dark-mode contrast, 44px touch targets, safe-area insets, and strict viewport containment across all form factors:

### Web / PWA Responsive Viewports

| Mobile (390px) | iPad / Tablet (820px) | Desktop / Laptop (1280px) |
| :---: | :---: | :---: |
| ![Mobile Main](docs/screenshots/web_main_390px.png) | ![Tablet Main](docs/screenshots/web_main_820px.png) | ![Desktop Main](docs/screenshots/web_main_1280px.png) |

---

### Memory & Preferences Vault

The **Memory Vault** synchronizes user preferences, habits, and learned notes with instant search and clear hierarchy:

| Mobile (390px) | iPad / Tablet (820px) | Desktop (1280px) |
| :---: | :---: | :---: |
| ![Mobile Vault](docs/screenshots/web_vault_390px.png) | ![Tablet Vault](docs/screenshots/web_vault_820px.png) | ![Desktop Vault](docs/screenshots/web_vault_1280px.png) |

- **Restrained Cards**: Neutral `#141824` containers with subtle borders and clear typography.
- **Pinned Priorities**: Amber status indicator (`★`) protected from eviction.
- **Categorization**: Sentence-case category badges (`General`, `Preference`).
- **Hierarchy**: Single primary cyan action button (`+ Add note`), outlined secondary inputs, subtle delete controls.

---

### Authentication Gateway

The **Authentication Gateway** provides secure role-based access control with native support for personal accounts:

| Mobile (390px) | iPad / Tablet (820px) | Desktop (1280px) |
| :---: | :---: | :---: |
| ![Mobile Auth](docs/screenshots/web_auth_390px.png) | ![Tablet Auth](docs/screenshots/web_auth_820px.png) | ![Desktop Auth](docs/screenshots/web_auth_1280px.png) |

- **Google OAuth**: High-contrast, pure-white button (`#ffffff`) with official Google colored logo.
- **GitHub Authentication**: Outlined secondary tile with personal GitHub account support.
- **Single Primary Action**: High-contrast cyan `Sign in` button with full-width mobile responsive stacking.
- **Input Overflow Protection**: Ellipsis truncation and horizontal scroll prevention on token fields.

---

### Cognitive Thinking Trace

Responses from the reasoning engine feature a collapsed, non-intrusive thinking trace:

![Thinking Trace](docs/screenshots/web_thinking_trace.png)

- **Collapsed Pill**: Minimalist `Thought for Ns ▾` pill with pulsing status indicator.
- **Natural Language Steps**: Human-readable milestone labels (e.g. *Intent & Scope Grounding*, *BM25 Memory Search*).
- **Clean Formatting**: Zero raw JSON or internal debugging artifacts displayed to end users.
- **Timer Freeze**: Timer immediately locks the final generation duration once streaming completes.

---

## 🎨 Shared Design Tokens

Project Libra shares identical design tokens between the Web/PWA interface (`web/static/tokens.css`) and PyQt6 Desktop GUI (`ui/tokens.py`, mapped via `ui/tokens.json`):

| Token Category | Values / Tokens | Usage |
| :--- | :--- | :--- |
| **Dark Palette** | `--bg-app: #09090b`<br>`--bg-surface: #121215`<br>`--bg-card: #18181b` | Base window, sidebar, and container surfaces |
| **Single Accent** | `--accent-cyan: #00d2ff` (`#38bdf8`) | Single primary action per screen and active states |
| **Borders** | `--border-subtle: rgba(255, 255, 255, 0.08)`<br>`--border-medium: rgba(255, 255, 255, 0.14)` | Dividers, card frames, input outlines |
| **Typography** | Sans: Inter / Segoe UI / System<br>Mono: SFMono / Consolas | High legibility on mobile and desktop |
| **Tap Targets** | `min-height: 44px; min-width: 44px;` | Full touch-first compliance on phones and tablets |

---

## 🛠️ Architecture & Core Components

```mermaid
graph TD
    UserClient[Web / Mobile PWA Client] -->|HTTPS / WSS| WebServer[FastAPI Server :8765]
    DesktopGUI[PyQt6 Desktop GUI] -->|IPC / Local API| CoreEngine[Project Libra Core]
    
    WebServer --> CoreEngine
    
    subgraph CoreEngine [Libra Neural Runtime]
        LLM[Local LLM Engine - Qwen3 / Ollama]
        TTS[Kokoro-82M TTS Audio Engine]
        Memory[SQLite FTS5 + Obsidian Markdown Vault]
        Sandbox[Docker Container Isolation / Sandbox]
        GitHubAPI[GitHub Issues Integration]
    end
    
    Memory <-->|Bidirectional Sync| VaultFiles[assets/vault/*.md]
    GitHubAPI <-->|Bug Reports| GitHubRemote[GitHub Issues API]
```

1. **FastAPI Web Engine (`web/server.py`)**: Asynchronous REST & WebSocket server providing session management, streaming LLM chat, audio replay, and OAuth authentication.
2. **Desktop GUI (`ui/gui.py`, `ui/spotlight_bar.py`)**: Hardware-accelerated PyQt6 interface featuring an interactive WebGL 3D orb, system tray integration, and universal `Alt+Space` spotlight command bar.
3. **Memory & Knowledge Vault (`core/memory.py`)**: Persistent facts stored in SQLite with BM25 FTS5 full-text indexing, continuously synced with local Obsidian Markdown notes.
4. **Multi-User Security & Isolation**: Cloudflare Zero Trust and token-based RBAC isolating host administration, registered testers, and guest sessions.

---

## 🚀 Getting Started

### Prerequisites
- Python 3.11+
- Windows 10/11 (with PowerShell)
- NVIDIA RTX GPU recommended for local inference (CPU fallback supported)

### Installation
```powershell
# Clone the repository
git clone https://github.com/REDACTED/LibraAi.git
cd LibraAi

# Set up virtual environment
python -m venv venv
.\venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### Launching Web / PWA Server
```powershell
.\venv\Scripts\python.exe -m uvicorn web.server:app --host 0.0.0.0 --port 8765
```
Open `http://localhost:8765` in your browser or install as a PWA on mobile via Safari / Chrome.

### Launching Desktop GUI
```powershell
.\venv\Scripts\python.exe ui/gui.py
```

### Running Automated Test Suite
```powershell
.\venv\Scripts\python.exe -m pytest tests/ -v
```

---

## 🎮 Zero-Stutter Gaming Mode (Phase 1)

Libra automatically detects competitive games via `psutil` (zero hooks, Riot Vanguard safe) and protects your GPU and CPU budget:

- **Pre-game (`RiotClientServices.exe`)**: Unloads GPU Ollama models early (`keep_alive=0`) without staying in light mode while no game is running.
- **In-game (`VALORANT-Win64-Shipping.exe`, `VALORANT.exe`, and configurable `gaming_mode.watched_processes` in `config.json`)**:
  - Unloads all Ollama GPU models (`keep_alive=0`), switches STT to CPU `faster-whisper` (`small`/`int8`), switches TTS to CPU Piper (`en_US-amy-medium.onnx`, fallback CPU Kokoro), keeps `openWakeWord` on CPU, and runs quick replies on-demand via `qwen3:1.7b` (`num_gpu=0`, `keep_alive=0s`) or defers heavy requests with *"I'll handle that after your game."*
  - Lowers priority of Libra **and** `ollama.exe` + runner processes to `BELOW_NORMAL` and caps CPU threads (default `2`).
  - Disables `GetAsyncKeyState` polling, `pyautogui`, `uiautomation`, and all screen capture; `AudioDucker` never touches game audio sessions.
  - Automatically restores normal mode, GPU models, priority, and threads when the game closes.
- **Manual Voice / API Controls**: Say *"gaming mode on"*, *"gaming mode off"*, or *"gaming mode auto"*, or `POST /api/gaming/mode` (`{"mode": "on"|"off"|"auto"}`).

---

## 🔌 Web App Connectors (`tools/connectors/`)

Libra uses a generic, allow-listed connector framework where **one connector = one file + one JSON schema** registered in [`ConnectorRegistry`](tools/connectors/base.py) and exposed to `local_desktop` via `SupervisorHub`:

- **Isolated Persistent Profiles**: Each connector stores its Playwright session in `.libra_profiles/<connector>` (gitignored, separate from your real Chrome profile). Never moves your real mouse or keyboard, and automatically disables in Gaming Mode.
- **Manual First-Run Login**: Say *"log in to Discord"* or *"log in to WhatsApp"* to open a headed Chromium window and sign in (password, 2FA, QR) yourself. Libra never stores or sees passwords or verification codes.
- **Risk Tiers, Rate Limiting & Untrusted Data**:
  - **Green tier** (auto-run): read-only actions, search, Spotify play/pause/search/queue/volume, health-checks.
  - **Amber tier** (spoken confirmation required): sending messages (`send_discord_message`, `send_whatsapp_message`). Libra reads back the exact recipient and text before sending, rate-limits sends (`connectors.max_sends_per_minute`, default `3`), and logs `(what, to whom, when)` locally in `logs/connector_actions.jsonl` without storing others' messages.
  - All incoming web content is wrapped in `<<<UNTRUSTED_EXTERNAL_DATA>>>` blocks so it can never trigger tools.
- **Structure-Based Selectors & Health Checks**: Selectors live in one `SELECTORS` section per connector (ARIA roles/labels). Say *"run Discord health check"* / *"run WhatsApp health check"* / *"run Spotify health check"* to see which selectors broke after an app update.
- **Built-in Connectors**:
  1. **Discord Web** (`tools/connectors/discord_connector.py`): `send_discord_message(contact, text)` via `Ctrl+K` quick switcher with fuzzy matching and disambiguation.
  2. **WhatsApp Web** (`tools/connectors/whatsapp_connector.py`): `send_whatsapp_message(contact, text)` with one-time QR login.
  3. **Spotify** (`tools/connectors/spotify_connector.py` + `tools/spotify_agent.py`): Official Spotify Web API (`play`, `pause`, `search`, `queue`, `volume`, `spotify_login`, `spotify_health_check`) using Premium playback scopes (`user-read-playback-state`, `user-modify-playback-state`, `user-read-currently-playing`) and `http://127.0.0.1:8888/callback` with OAuth tokens stored strictly in Windows Credential Manager (`keyring`). Automatically launches the installed Spotify desktop app and polls `/me/player/devices` if no device is online, transfers playback to your PC when inactive, verifies playback via `GET /me/player` before claiming success, and never uses Playwright's bundled Chromium (lacks Widevine DRM) or simulated OS media keys.

---

## 🗺️ Roadmap & Upcoming Projects
See [`docs/PLANNING.md`](docs/PLANNING.md) for the active roadmap and upcoming hardware plans (including the dedicated secondary Libra PC hybrid native/Chromium node).

---

## 🎙️ End-of-Speech VAD & Voice Barge-In (Phase 2)

Configured under `vad` in `config.json` (100% CPU-only Silero VAD):

- **Tunable Silence Threshold**: Default `silence_cutoff_sec: 1.0` (tunable `0.3–3.0s`) so natural mid-sentence pauses don't cut you off.
- **Click/Pop Rejection**: Requires `min_speech_frames` (default `3` ≈ 96 ms) before latching speech start, ignoring brief keyboard clicks during silence, and cleanly resets Silero LSTM state between turns.
- **Natural Speech Barge-In & Echo Safeguard**: Speak over Libra during TTS playback to cut her off and immediately continue your sentence (backed by NLMS echo cancellation). If 3 false triggers occur within 30 seconds without real transcribed speech, free-speech barge-in auto-disables for the session and tells you why (explicit *"Hey Libra"* / *"Stop"* still work). Both free-speech barge-in and AEC are skipped entirely in Gaming Mode.

---

## 📄 License
This project is licensed under the MIT License.



