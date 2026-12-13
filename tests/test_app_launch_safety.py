import ast
import contextlib
import json
import os
import subprocess
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from core.app_audit import record_app_audit_event, sanitize_audit_text
from core.dispatcher import SafeOSDispatcher
from core.folder_watchdog import AutomatedFolderWatchdog
from core.game_discovery import GameDiscoveryEngine
from core.idle_daemon import IdleTaskDaemon
from core.llm import LocalLLM
from core.memory import SemanticMemory
from core.model_manager import ModelManager
from core.orchestrator import SupervisorHub
from core.persona import PersonaEngine
from core.stt import SpeechToText
from core.vram_governor import get_vram_governor
from tools.chrome_agent import ChromeProfileManager
from tools.system_actions import launch_any_application


class AppLaunchSpy:
    """
    Intercepts subprocess.Popen (including subprocess.run), os.startfile, and webbrowser.open.
    Records EVERY call with its exact command line and classifies each call as either:
      - allow-listed non-launch discovery/housekeeping/close (Get-StartApps, taskkill, nvidia-smi, es.exe, ldconfig)
      - an actual APP-LAUNCH attempt (exe, .lnk, .url, explorer.exe, cmd start, protocol URI, startfile, webbrowser.open)
    """

    def __init__(self):
        self.all_calls: list[dict] = []
        self.app_launches: list[dict] = []
        self.housekeeping_calls: list[dict] = []

    @staticmethod
    def _format_cmd(cmd) -> str:
        if isinstance(cmd, (list, tuple)):
            return " ".join(str(x) for x in cmd)
        return str(cmd)

    @staticmethod
    def is_non_launch_housekeeping(kind: str, cmd, stack_files: list[str]) -> bool:
        """
        Returns True ONLY for explicitly allow-listed non-launch discovery, telemetry,
        stdlib library probing, or process-termination (taskkill) commands.
        os.startfile and webbrowser.open are ALWAYS classified as app launches.
        """
        if kind in ("os.startfile", "webbrowser.open"):
            return False

        # Python stdlib ctypes.util.find_library probes (ldconfig / gcc -Wl,-t on Linux)
        if any(f.endswith("ctypes/util.py") for f in stack_files):
            return True

        parts = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        if not parts:
            return False

        exe = os.path.basename(parts[0]).lower().strip("\"'")
        full_lower = " ".join(parts).lower()

        # 1. Read-only UWP / Start Menu discovery: powershell ... Get-StartApps | ConvertTo-Json
        if exe in ("powershell", "powershell.exe", "pwsh", "pwsh.exe") and "get-startapps" in full_lower:
            return True

        # 2. Process close / termination command: taskkill / taskkill.exe
        if exe in ("taskkill", "taskkill.exe"):
            return True

        # 3. Read-only GPU VRAM telemetry: nvidia-smi
        if exe in ("nvidia-smi", "nvidia-smi.exe"):
            return True

        # 4. Read-only Voidtools Everything search CLI: es.exe -n ...
        if exe == "es.exe":
            return True

        return False

    def record_popen(self, *args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        stack_frames = traceback.extract_stack()
        stack_files = [frame.filename.replace("\\", "/") for frame in stack_frames]
        caller = next(
            (
                f"{os.path.basename(f.filename)}:{f.lineno}({f.name})"
                for f in reversed(stack_frames[:-1])
                if "subprocess.py" not in f.filename and "mock.py" not in f.filename
            ),
            "unknown",
        )
        entry = {
            "kind": "subprocess.Popen",
            "cmd": cmd,
            "cmd_str": self._format_cmd(cmd),
            "caller": caller,
        }
        self.all_calls.append(entry)
        if self.is_non_launch_housekeeping("subprocess.Popen", cmd, stack_files):
            self.housekeeping_calls.append(entry)
        else:
            self.app_launches.append(entry)

        # Return a harmless mock process handle so subprocess.run callers complete cleanly.
        # On Windows, taskkill.exe returns 128 when no matching process is running.
        parts = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        exe_name = os.path.basename(parts[0]).lower().strip("\"'") if parts else ""
        rc = 128 if exe_name in ("taskkill", "taskkill.exe") else 0
        proc = MagicMock()
        proc.communicate.return_value = ("", "")
        proc.poll.return_value = rc
        proc.wait.return_value = rc
        proc.returncode = rc
        proc.__enter__.return_value = proc
        proc.__exit__.return_value = False
        return proc

    def record_startfile(self, path, *args, **kwargs):
        entry = {
            "kind": "os.startfile",
            "cmd": path,
            "cmd_str": str(path),
            "caller": "os.startfile",
        }
        self.all_calls.append(entry)
        self.app_launches.append(entry)

    def record_webbrowser(self, url, *args, **kwargs):
        entry = {
            "kind": "webbrowser.open",
            "cmd": url,
            "cmd_str": str(url),
            "caller": "webbrowser.open",
        }
        self.all_calls.append(entry)
        self.app_launches.append(entry)

    def format_calls(self, entries: list[dict] | None = None) -> str:
        items = self.all_calls if entries is None else entries
        if not items:
            return "<none>"
        return "\n".join(
            f"  [{i}] {e['kind']}: {e['cmd_str']!r} (from {e['caller']})"
            for i, e in enumerate(items, 1)
        )


@contextlib.contextmanager
def spy_app_launches():
    """Context manager intercepting Popen, os.startfile (when available), and webbrowser.open."""
    spy = AppLaunchSpy()
    stack = contextlib.ExitStack()
    with stack:
        stack.enter_context(patch("subprocess.Popen", side_effect=spy.record_popen))
        stack.enter_context(patch("webbrowser.open", side_effect=spy.record_webbrowser))
        if hasattr(os, "startfile"):
            stack.enter_context(patch("os.startfile", side_effect=spy.record_startfile))
        yield spy


@pytest.fixture(autouse=True)
def hermetic_host_isolation():
    """
    Keeps all tests in this module 100% hermetic on Windows 11 and Linux:
      - Stops any active singleton VRAMAutoGovernor thread and prevents background polling
        (so Riot Client / games / GPU tools on the host PC never trigger PRE_GAME or nvidia-smi).
      - Disables background AutomatedFolderWatchdog, IdleTaskDaemon, vault watchdog, and Ollama warmup threads.
      - Stubs Ollama embedding/tags calls, ChromeProfileManager, and psutil.process_iter
        so tests never depend on whether Riot Client, Ollama, or Chrome is running.
    """
    gov = get_vram_governor()
    gov.stop()
    with patch("psutil.process_iter", return_value=[]), \
         patch.object(AutomatedFolderWatchdog, "start", return_value=None), \
         patch.object(IdleTaskDaemon, "run_maintenance_cycle", return_value={"status": "skipped", "tasks_completed": []}), \
         patch.object(gov, "start", return_value=None), \
         patch.object(LocalLLM, "_warmup_model", return_value=None), \
         patch.object(SemanticMemory, "embed_text", lambda self, _t: [0.0] * getattr(self, "dim", 768)), \
         patch.object(SemanticMemory, "start_vault_watchdog", return_value=None), \
         patch.object(ModelManager, "_fetch_available_models", return_value=["qwen3:8b", "nomic-embed-text"]), \
         patch.object(ChromeProfileManager, "get_profiles", return_value=[]), \
         patch.object(ChromeProfileManager, "launch_chrome", return_value={"status": "success"}):
        yield
    gov.stop()


def _make_seeded_discovery(tmp_path) -> GameDiscoveryEngine:
    """Builds a deterministic in-memory GameDiscoveryEngine with fake local binaries."""
    roblox_exe = tmp_path / "RobloxPlayerBeta.exe"
    roblox_exe.write_bytes(b"MZ")
    roblox_studio_exe = tmp_path / "RobloxStudioBeta.exe"
    roblox_studio_exe.write_bytes(b"MZ")
    valorant_exe = tmp_path / "VALORANT.exe"
    valorant_exe.write_bytes(b"MZ")
    overwatch_exe = tmp_path / "Overwatch.exe"
    overwatch_exe.write_bytes(b"MZ")
    discord_exe = tmp_path / "Discord.exe"
    discord_exe.write_bytes(b"MZ")
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_bytes(b"MZ")
    blender_exe = tmp_path / "blender.exe"
    blender_exe.write_bytes(b"MZ")
    vlc_exe = tmp_path / "vlc.exe"
    vlc_exe.write_bytes(b"MZ")

    disc = GameDiscoveryEngine.__new__(GameDiscoveryEngine)
    disc.apps = {
        "roblox": {
            "name": "Roblox",
            "launch_type": "executable",
            "target": str(roblox_exe),
            "source": "Roblox Local",
        },
        "roblox player": {
            "name": "Roblox Player",
            "launch_type": "executable",
            "target": str(roblox_exe),
            "source": "Start Menu",
        },
        "roblox studio": {
            "name": "Roblox Studio",
            "launch_type": "executable",
            "target": str(roblox_studio_exe),
            "source": "Start Menu",
        },
        "valorant": {
            "name": "Valorant",
            "launch_type": "executable",
            "target": str(valorant_exe),
            "source": "Riot Games",
        },
        "overwatch": {
            "name": "Overwatch",
            "launch_type": "executable",
            "target": str(overwatch_exe),
            "source": "Steam",
        },
        "discord": {
            "name": "Discord",
            "launch_type": "executable",
            "target": str(discord_exe),
            "source": "Start Menu",
        },
        "google chrome": {
            "name": "Google Chrome",
            "launch_type": "executable",
            "target": str(chrome_exe),
            "source": "Start Menu",
        },
        "blender": {
            "name": "Blender",
            "launch_type": "executable",
            "target": str(blender_exe),
            "source": "Start Menu",
        },
        "vlc media player": {
            "name": "VLC Media Player",
            "launch_type": "executable",
            "target": str(vlc_exe),
            "source": "Start Menu",
        },
    }
    return disc


def _make_hub(tmp_path):
    audit_log = tmp_path / "audit.jsonl"
    disc = _make_seeded_discovery(tmp_path)
    # Prevent LocalLLM.__init__ -> SafeOSDispatcher() -> GameDiscoveryEngine().refresh() from hitting host OS
    with patch.object(GameDiscoveryEngine, "refresh", lambda self: setattr(self, "apps", {})):
        llm = LocalLLM()
    llm.dispatcher = SafeOSDispatcher(discovery=disc, audit_log_path=str(audit_log))
    llm.folder_watchdog.discovery_engine = disc
    llm.call_ollama = MagicMock(return_value="Understood.")
    llm.chrome_mgr.launch_chrome = MagicMock(return_value={"status": "success"})
    llm.chrome_mgr.get_profiles = MagicMock(return_value=[])
    hub = SupervisorHub(llm=llm)
    return hub, llm, audit_log


def _read_audit_entries(audit_path) -> list[dict]:
    if not os.path.exists(audit_path):
        return []
    with open(audit_path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


# ---------------------------------------------------------------------------
# 1. STARTUP LAUNCHES NOTHING
# ---------------------------------------------------------------------------
def test_startup_launches_nothing(tmp_path):
    """
    Initializing discovery, dispatcher, LLM, supervisor, watchdog, and idle daemon must never
    launch any application or game (allow-listed Get-StartApps discovery is permitted).
    """
    GameDiscoveryEngine._UWP_CACHE = None

    with spy_app_launches() as spy, \
         patch.object(SafeOSDispatcher, "launch_app", side_effect=AssertionError("launch_app called during startup")):
        disc = GameDiscoveryEngine()
        disc.refresh()
        disp = SafeOSDispatcher(discovery=disc, audit_log_path=str(tmp_path / "startup_audit.jsonl"))
        with patch.object(GameDiscoveryEngine, "refresh", lambda self: setattr(self, "apps", {})):
            llm = LocalLLM()
        llm.dispatcher = disp
        hub = SupervisorHub(llm=llm)
        watchdog = AutomatedFolderWatchdog(disc)
        daemon = IdleTaskDaemon(memory=llm.memory, idle_threshold_sec=9999)

        assert hub is not None
        assert watchdog is not None
        assert daemon is not None
        assert spy.app_launches == [], (
            f"Unexpected APP-LAUNCH command(s) during startup:\n{spy.format_calls(spy.app_launches)}\n"
            f"All captured calls:\n{spy.format_calls()}"
        )


def test_gui_worker_has_startup_wake_grace_period():
    """Verify VoiceAssistantWorker defines a >=2.0s startup wake-word grace window and flushes startup mic audio."""
    gui_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ui", "gui.py"))
    src = open(gui_path, "r", encoding="utf-8").read()
    tree = ast.parse(src, filename=gui_path)

    grace_val = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "VoiceAssistantWorker":
            for item in node.body:
                if isinstance(item, ast.Assign):
                    for target in item.targets:
                        if isinstance(target, ast.Name) and target.id == "STARTUP_WAKE_GRACE_SEC":
                            grace_val = ast.literal_eval(item.value)
    assert grace_val is not None and float(grace_val) >= 2.0
    assert "startup_grace_until" in src
    assert "input_source=input_source" in src
    assert "stt_meta=stt_meta" in src


# ---------------------------------------------------------------------------
# 2. CLOSING ANOTHER APP OR NEGATED/NON-LAUNCH PHRASES NEVER LAUNCHES ANYTHING
# ---------------------------------------------------------------------------
def test_close_something_else_never_launches(tmp_path):
    """'close something else', misheard closes, negated opens, and screen clicks must never launch any app."""
    hub, llm, audit_log = _make_hub(tmp_path)

    prompts_that_must_never_launch = [
        "close chrome",
        "close discord",
        "close the open player",
        "close the open chrome",
        "close the open roblox",
        "close my crow",
        "close my crom",
        "Okay now I want you to close this card for me. Thank you.",
        "shut down notepad",
        "force quit vlc",
        "don't open Roblox",
        "do not launch Valorant",
        "why did you open Roblox?",
        "I didn't ask you to open Roblox",
        "I'm gonna kill you.",
        "Hey Libra, do you see there's a green launch button on my screen? Can you help me to click it?",
    ]

    with spy_app_launches() as spy:
        for prompt in prompts_that_must_never_launch:
            res = hub.execute(prompt)
            assert res.get("action") != "open_app", f"Prompt '{prompt}' unexpectedly routed to open_app: {res}"
            assert spy.app_launches == [], (
                f"Prompt '{prompt}' spawned an app-launch command:\n{spy.format_calls(spy.app_launches)}\n"
                f"All calls:\n{spy.format_calls()}"
            )
            # When nothing was running, close_app must report not_found — never falsely claim 'Closed ...'
            if res.get("action") == "close_app":
                assert res.get("status") == "not_found"
                assert "no active running process" in res.get("voice_response", "").lower()

        # Sticky pending_action regression test:
        # Even if user previously said "Okay now, launch...", saying "close player"
        # must route to close_app, clear pending_action, and NEVER launch Roblox.
        t1 = hub.execute("Okay now, launch...")
        assert t1.get("status") == "clarification_needed"
        assert llm.session_state.get("pending_action") == "open_app"

        t2 = hub.execute("close player")
        assert t2.get("action") == "close_app", f"Expected close_app after pending_action, got: {t2}"
        assert llm.session_state.get("pending_action") is None
        assert spy.app_launches == [], (
            f"close player after pending_action spawned app launch:\n{spy.format_calls(spy.app_launches)}"
        )

        # Direct dispatcher guard rejects close/negation strings
        ok, _ = llm.dispatcher.launch_app("close roblox", dry_run=False, raw_trigger="close roblox")
        assert ok is False
        assert spy.app_launches == []

    entries = _read_audit_entries(audit_log)
    close_events = [e for e in entries if e["event"] in ("close", "close_blocked")]
    assert len(close_events) >= 8


# ---------------------------------------------------------------------------
# 3. LOW-SCORE FUZZY MATCHES ASK FOR CONFIRMATION INSTEAD OF LAUNCHING
# ---------------------------------------------------------------------------
def test_low_score_fuzzy_match_asks_confirmation_and_handles_yes_no(tmp_path):
    """Fuzzy matches below HIGH_FUZZY_THRESHOLD ask 'Did you mean X?' and only launch on explicit 'yes'."""
    hub, llm, audit_log = _make_hub(tmp_path)

    with spy_app_launches() as spy:
        # "blendar" vs "blender" -> SequenceMatcher ratio ~0.857 (between 0.65 and 0.88)
        res = hub.execute("open blendar")
        assert res.get("action") == "confirm_app_launch"
        assert res.get("requires_confirmation") is True
        assert res.get("suggested_app") == "Blender"
        assert "did you mean blender" in res.get("voice_response", "").lower()
        assert spy.app_launches == [], f"Unexpected launch:\n{spy.format_calls(spy.app_launches)}"

        # Declining with "no" cancels without launching
        cancel_res = hub.execute("no")
        assert cancel_res.get("status") == "cancelled"
        assert llm.pending_app_launch_confirmation is None
        assert spy.app_launches == []

        # Trigger again, then confirm with "yes" -> launches Blender
        res2 = hub.execute("open blendar")
        assert res2.get("requires_confirmation") is True
        assert spy.app_launches == []

        confirm_res = hub.execute("yes")
        assert confirm_res.get("action") == "open_app"
        assert confirm_res.get("status") == "success"
        assert llm.pending_app_launch_confirmation is None
        assert len(spy.app_launches) == 1, f"Expected 1 launch, got:\n{spy.format_calls(spy.app_launches)}"
        assert "blender.exe" in spy.app_launches[0]["cmd_str"].lower()

        # Trigger a third time, then give an unrelated close command -> must NOT launch Blender
        # (Windows taskkill.exe is classified as housekeeping/close, NOT an app launch)
        res3 = hub.execute("open blendar")
        assert res3.get("requires_confirmation") is True
        unrelated = hub.execute("close discord")
        assert unrelated.get("action") == "close_app"
        assert llm.pending_app_launch_confirmation is None
        assert len(spy.app_launches) == 1, (
            f"Unrelated close triggered an app launch:\n{spy.format_calls(spy.app_launches)}"
        )

    entries = _read_audit_entries(audit_log)
    assert any(e["event"] == "launch_confirm_requested" and e["resolved_app"] == "Blender" for e in entries)
    assert any(e["outcome"] == "cancelled_by_user" and e["resolved_app"] == "Blender" for e in entries)
    assert any(e["event"] == "launch" and e["outcome"] == "success" and e["resolved_app"] == "Blender" for e in entries)


# ---------------------------------------------------------------------------
# 4. GAME DENYLIST / NO FUZZY GAME LAUNCHES + EXPLICIT "OPEN ROBLOX" STILL WORKS
# ---------------------------------------------------------------------------
def test_game_denylist_blocks_fuzzy_and_allows_explicit_open_roblox(tmp_path):
    """Protected games (Roblox, Valorant) must NEVER fuzzy-launch; explicit 'open Roblox' still works."""
    hub, llm, audit_log = _make_hub(tmp_path)

    with spy_app_launches() as spy, patch("shutil.which", return_value=None):
        # High-score fuzzy typo on Roblox ("robox" -> 0.909) MUST still ask confirmation, never auto-launch
        r_typo = hub.execute("open robox")
        assert r_typo.get("action") == "confirm_app_launch"
        assert r_typo.get("requires_confirmation") is True
        assert "roblox" in (r_typo.get("suggested_app") or "").lower()
        assert spy.app_launches == [], f"Fuzzy 'open robox' launched:\n{spy.format_calls(spy.app_launches)}"
        llm.pending_app_launch_confirmation = None

        # High-score fuzzy typo on Valorant ("valorent" -> 0.875) MUST ask confirmation, never auto-launch
        r_val_typo = hub.execute("open valorent")
        assert r_val_typo.get("action") == "confirm_app_launch"
        assert r_val_typo.get("requires_confirmation") is True
        assert spy.app_launches == [], f"Fuzzy 'open valorent' launched:\n{spy.format_calls(spy.app_launches)}"
        llm.pending_app_launch_confirmation = None

        # Unrelated fuzzy words near Roblox must ask confirmation, never launch
        for fuzzy_query in ["open dropbox", "open robot", "open rolex"]:
            res = hub.execute(fuzzy_query)
            assert spy.app_launches == [], (
                f"'{fuzzy_query}' unexpectedly launched an app:\n{spy.format_calls(spy.app_launches)}\nResult: {res}"
            )
            llm.pending_app_launch_confirmation = None

        # Generic stop/partial words & unknown apps MUST return not_found, NEVER spawn anything,
        # and NEVER lie with "Booting up ..."
        for nomatch_query in ["open player", "open studio", "open nonexistentxyzapp"]:
            before_calls = len(spy.all_calls)
            res = hub.execute(nomatch_query)
            assert res.get("status") == "not_found", f"Expected not_found for '{nomatch_query}', got: {res}"
            assert res.get("match_type") == "none"
            assert res.get("fuzzy_score") == 0.0
            voice_low = (res.get("voice_response") or "").lower()
            assert "couldn't find" in voice_low, f"Expected 'couldn't find' for '{nomatch_query}', got: {voice_low!r}"
            assert "booting up" not in voice_low and "launching" not in voice_low, (
                f"PersonaEngine falsely claimed launch on no-match '{nomatch_query}': {voice_low!r}"
            )
            assert spy.app_launches == [], (
                f"No-match '{nomatch_query}' spawned an app-launch command:\n{spy.format_calls(spy.app_launches)}"
            )
            if nomatch_query in ("open player", "open studio"):
                new_calls = spy.all_calls[before_calls:]
                assert new_calls == [], (
                    f"Generic no-match '{nomatch_query}' invoked unexpected subprocess:\n{spy.format_calls(new_calls)}"
                )
            llm.pending_app_launch_confirmation = None

        # Explicit "Open Roblox" MUST still work!
        r_roblox = hub.execute("Open Roblox")
        assert r_roblox.get("action") == "open_app"
        assert r_roblox.get("status") == "success"
        assert len(spy.app_launches) == 1, f"Expected 1 Roblox launch, got:\n{spy.format_calls(spy.app_launches)}"
        assert "robloxplayerbeta.exe" in spy.app_launches[0]["cmd_str"].lower()

        # Explicit "fire up Roblox" MUST also work!
        r_fire = hub.execute("fire up Roblox")
        assert r_fire.get("action") == "open_app"
        assert r_fire.get("status") == "success"
        assert len(spy.app_launches) == 2

        # Protected games must NOT be auto-recorded into PreAct cached macros
        macro_check = llm.memory.get_action_macro("local_desktop:open roblox")
        assert macro_check is None


def test_no_match_never_spawns_or_claims_booting_across_all_routes(tmp_path):
    """
    Verifies no raw-name launch, no shell start fallback, and no false 'Booting up' voice
    exists across dispatcher, system_actions, PersonaEngine, or close_app.
    """
    hub, llm, audit_log = _make_hub(tmp_path)

    with spy_app_launches() as spy, patch("shutil.which", return_value=None):
        # 1. Direct SafeOSDispatcher.launch_app no-match
        ok, msg = llm.dispatcher.launch_app("nonexistent_app_zz", dry_run=False, raw_trigger="open nonexistent_app_zz")
        assert ok is False
        assert "couldn't find" in msg.lower()
        assert spy.app_launches == []

        # 2. tools.system_actions.launch_any_application no-match (uses SafeOSDispatcher with zero raw fallback)
        with patch("tools.system_actions._get_dispatcher", return_value=llm.dispatcher):
            ok_sa, msg_sa = launch_any_application("nonexistent_app_zz", dry_run=False)
        assert ok_sa is False
        assert "couldn't find" in msg_sa.lower()
        assert spy.app_launches == []

        # 3. PersonaEngine must NEVER rewrite an error/not-found response into "Booting up ..."
        persona = PersonaEngine()
        rewritten = persona.humanize_response(
            "I couldn't find an installed application matching 'player'.",
            action_type="open_app",
            context={"target": "player", "status": "not_found"},
        )
        assert "couldn't find" in rewritten.lower()
        assert "booting up" not in rewritten.lower()

        # 4. Simulated win32 close_app on unknown app: taskkill is allowed as close, ZERO app launches
        with patch("core.dispatcher.sys.platform", "win32"), \
             patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            ok_c, msg_c = llm.dispatcher.close_app("nonexistent_app_zz", dry_run=False, raw_trigger="close nonexistent_app_zz")
        assert ok_c is False
        assert spy.app_launches == [], (
            f"close_app triggered an app launch:\n{spy.format_calls(spy.app_launches)}"
        )

    entries = _read_audit_entries(audit_log)
    assert any(e["event"] == "launch_blocked" and e["outcome"] == "not_found" for e in entries)


# ---------------------------------------------------------------------------
# 5. STT HALLUCINATION GUARD
# ---------------------------------------------------------------------------
def test_stt_transcribe_with_metadata_rejects_noise_and_hallucinations():
    """SpeechToText rejects sub-noise-floor hiss, high no_speech_prob, low avg_logprob, and phantom phrases."""
    stt = SpeechToText(lazy_load=True)
    stt.use_faster = True
    stt.model = MagicMock()
    stt.device = "cpu"

    # 1. Sub-noise-floor hiss (peak ~0.004) rejected BEFORE calling Whisper
    quiet_audio = (np.random.default_rng(42).normal(0, 0.001, 16000)).astype(np.float32)
    res_quiet = stt.transcribe_with_metadata(quiet_audio)
    assert res_quiet["text"] == ""
    assert res_quiet["rejected"] is True
    assert res_quiet["reject_reason"] == "below_noise_floor"
    assert stt.model.transcribe.call_count == 0

    loud_audio = (np.sin(np.linspace(0, 40 * np.pi, 16000)) * 0.25).astype(np.float32)

    # 2. High no_speech_prob rejected
    seg_nospeech = SimpleNamespace(
        text="open roblox",
        no_speech_prob=0.72,
        avg_logprob=-0.40,
        compression_ratio=1.1,
    )
    stt.model.transcribe.return_value = ([seg_nospeech], SimpleNamespace(language="en"))
    res_ns = stt.transcribe_with_metadata(loud_audio)
    assert res_ns["text"] == ""
    assert res_ns["rejected"] is True
    assert res_ns["reject_reason"] == "high_no_speech_prob"

    # 3. Very low avg_logprob rejected
    seg_lowlp = SimpleNamespace(
        text="open roblox",
        no_speech_prob=0.10,
        avg_logprob=-1.25,
        compression_ratio=1.1,
    )
    stt.model.transcribe.return_value = ([seg_lowlp], SimpleNamespace(language="en"))
    res_lp = stt.transcribe_with_metadata(loud_audio)
    assert res_lp["text"] == ""
    assert res_lp["rejected"] is True
    assert res_lp["reject_reason"] == "low_avg_logprob"

    # 4. Whisper phantom phrase ("Thanks for watching.") rejected
    seg_phantom = SimpleNamespace(
        text="Thanks for watching.",
        no_speech_prob=0.10,
        avg_logprob=-0.25,
        compression_ratio=1.1,
    )
    stt.model.transcribe.return_value = ([seg_phantom], SimpleNamespace(language="en"))
    res_ph = stt.transcribe_with_metadata(loud_audio)
    assert res_ph["text"] == ""
    assert res_ph["rejected"] is True
    assert res_ph["reject_reason"] == "whisper_phantom_phrase"

    # 5. Clear speech accepted with high confidence
    seg_good = SimpleNamespace(
        text="Open Roblox",
        no_speech_prob=0.04,
        avg_logprob=-0.18,
        compression_ratio=1.05,
    )
    stt.model.transcribe.return_value = ([seg_good], SimpleNamespace(language="en"))
    res_good = stt.transcribe_with_metadata(loud_audio)
    assert res_good["text"] == "Open Roblox"
    assert res_good["rejected"] is False
    assert res_good["is_low_confidence"] is False
    assert res_good["confidence"] >= 0.75


def test_voice_stt_hallucination_guard_blocks_short_low_conf_and_fuzzy(tmp_path):
    """Voice-originated short, low-confidence, or fuzzy-only transcripts must never launch apps."""
    hub, llm, audit_log = _make_hub(tmp_path)

    with spy_app_launches() as spy:
        # 1. Very short voice transcript ("open") must not arm pending_action
        r_short = hub.execute(
            "open",
            input_source="voice",
            stt_meta={"avg_logprob": -0.30, "no_speech_prob": 0.10, "confidence": 0.85, "is_low_confidence": False},
        )
        assert r_short.get("blocked_by_stt_guard") is True
        assert llm.session_state.get("pending_action") is None
        assert spy.app_launches == []

        # 2. Low-confidence voice "open roblox" must not launch
        r_lowconf = hub.execute(
            "open roblox",
            input_source="voice",
            stt_meta={"avg_logprob": -0.92, "no_speech_prob": 0.20, "confidence": 0.48, "is_low_confidence": True},
        )
        assert r_lowconf.get("blocked_by_stt_guard") is True
        assert spy.app_launches == []

        # 3. High no_speech_prob voice "open roblox" must not launch
        r_nospeech = hub.execute(
            "open roblox",
            input_source="voice",
            stt_meta={"avg_logprob": -0.25, "no_speech_prob": 0.55, "confidence": 0.70, "is_low_confidence": False},
        )
        assert r_nospeech.get("blocked_by_stt_guard") is True
        assert spy.app_launches == []

        # 4. Fuzzy-only voice match ("open blendar") must not launch
        r_fuzzy_voice = hub.execute(
            "open blendar",
            input_source="voice",
            stt_meta={"avg_logprob": -0.20, "no_speech_prob": 0.05, "confidence": 0.90, "is_low_confidence": False},
        )
        assert r_fuzzy_voice.get("blocked_by_stt_guard") is True
        assert spy.app_launches == []

        # 5. Clear, high-confidence, explicit voice "open roblox" succeeds
        r_clear = hub.execute(
            "open roblox",
            input_source="voice",
            stt_meta={"avg_logprob": -0.18, "no_speech_prob": 0.04, "confidence": 0.92, "is_low_confidence": False},
        )
        assert r_clear.get("action") == "open_app"
        assert r_clear.get("status") == "success"
        assert len(spy.app_launches) == 1


# ---------------------------------------------------------------------------
# 6. AUDIT LOG COMPLETENESS & PRIVACY REDACTION
# ---------------------------------------------------------------------------
def test_audit_log_records_fields_and_redacts_secrets_and_messages(tmp_path):
    """Audit log captures timestamp/trigger/route/resolved_app/fuzzy_score and redacts passwords & message text."""
    audit_log = tmp_path / "privacy_audit.jsonl"

    # Direct sanitizer tests
    redacted_pw = sanitize_audit_text("open discord password=MySuperSecret123! token: ghp_abc1234567890xyz")
    assert "MySuperSecret123!" not in redacted_pw
    assert "ghp_abc1234567890xyz" not in redacted_pw
    assert "[REDACTED]" in redacted_pw

    redacted_msg = sanitize_audit_text("message Alice saying hey meet me at 9pm private address 123 Main St")
    assert "private address" not in redacted_msg
    assert "9pm" not in redacted_msg
    assert "[REDACTED_MESSAGE]" in redacted_msg

    # Record a real event via audit logger and inspect raw file contents
    record_app_audit_event(
        event="launch",
        outcome="success",
        raw_trigger='open discord password=TopSecret999 and message Bob saying "here is my private note"',
        route="llm.open_app_explicit",
        requested_target="discord",
        resolved_app="Discord",
        resolved_target="Discord.exe",
        match_type="allowlist",
        fuzzy_score=1.0,
        is_game=False,
        dry_run=False,
        detail="Launching Discord.",
        audit_log_path=str(audit_log),
    )

    raw_file = audit_log.read_text(encoding="utf-8")
    assert "TopSecret999" not in raw_file
    assert "here is my private note" not in raw_file

    entries = _read_audit_entries(audit_log)
    assert len(entries) == 1
    entry = entries[0]
    for required_key in ("timestamp", "event", "outcome", "raw_trigger", "route", "resolved_app", "fuzzy_score"):
        assert required_key in entry
    assert entry["route"] == "llm.open_app_explicit"
    assert entry["resolved_app"] == "Discord"
    assert entry["fuzzy_score"] == 1.0
