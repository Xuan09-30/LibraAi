import os
import re
import json
import time
import threading
import requests
import pytz
from datetime import datetime
from typing import Optional, Dict, Any, List, Generator

from core.memory import MemoryCore, SemanticMemory
from core.command_normalizer import match_open_app_command, resolve_app_target, strip_command_prefixes
from core.research import HardenedResearchEngine
from core.scheduler import ReminderEngine
from core.dispatcher import SafeOSDispatcher
from core.game_discovery import GameDiscoveryEngine
from core.app_audit import record_app_audit_event
from core.folder_watchdog import AutomatedFolderWatchdog
from core.spatial import SpatialGroundingEngine
from core.session import SessionManager
from core.text_cleaner import normalize_for_tts
from tools.places_engine import PlacesDiscoveryEngine
from tools.system_monitor import SystemMonitor
from tools.file_manager import FileManager
from core.model_manager import (
    ModelManager,
    OLLAMA_NUM_CTX_DEFAULT,
    OLLAMA_NUM_CTX_GAMING,
    get_model_num_ctx,
    resolve_ollama_host,
)
from tools.clipboard_agent import ClipboardAgent
from tools.document_rag import DocumentRAGEngine
from tools.security_scanner import SecurityScanner
from core.workspaces import WorkspaceManager
from tools.spotify_agent import SpotifyAgent
from tools.media_controller import MediaController
from core.briefing import BriefingAndWorkspaces, BriefingEngine
from tools.knowledge_agent import get_entity_summary
from tools.search_agent import search_live_web
from tools.system_actions import launch_any_application, close_any_application, find_and_open_file, web_search
from tools.weather import get_forecast_for_iso_date, get_weekly_forecast, get_weather, geocode_location
from core.persona import PersonaEngine
from core.skill_forge import SkillForge
from core.habit_learner import HabitLearner
from core.scratchpad import AgentScratchpad
from core.clarifier import AmbiguityDetector
from core.self_refine import ExecutionRefiner
from core.sentiment_detector import SentimentAdapter
from core.context_distiller import ContextDistiller
from core.artifact_manager import ArtifactManager
from tools.data_scientist import DataScienceAgent
from tools.free_utilities import FreeUtilityBelt
from tools.window_context import ActiveWindowEngine
from core.idle_daemon import IdleTaskDaemon
from core.mcp_client import LibraMCPClient
from tools.chrome_agent import ChromeProfileManager
from tools.gui_control import GUIControlAgent
from tools.remote_gui_control import create_gui_control_agent
from core.vram_governor import get_vram_governor


def _should_fast_path_open_app(text: str, known_apps: Any) -> Optional[str]:
    # fast path: anchored start-of-command only; see core/command_normalizer.py
    target = match_open_app_command(text)
    if not target:
        return None
    return resolve_app_target(target, known_apps)


def condense_spelling(text: str) -> str:
    """Condenses spaced-out spellings and corrects common acoustic STT mishearings."""
    text = re.sub(r"(?:\b[a-zA-Z]\b\s+){2,}\b[a-zA-Z]\b", lambda m: m.group(0).replace(" ", ""), text)
    text = re.sub(r"\bbatch\s*marks\b", "benchmarks", text, flags=re.IGNORECASE)
    text = re.sub(r"\bbatch\s*mark\b", "benchmark", text, flags=re.IGNORECASE)
    text = re.sub(r"\bwhat\s+(?:a\s+man|am\s+i)\s+walk(?:ing)?\s+on\b", "what am I working on", text, flags=re.IGNORECASE)
    text = re.sub(r"\bwhat\s+a\s+man\s+working\s+on\b", "what am I working on", text, flags=re.IGNORECASE)
    text = re.sub(r"\bwhat(?:'m|\s+i'm|\s+i\s+am)\s+(?:working|walking)\s+on\b", "what am I working on", text, flags=re.IGNORECASE)
    return text


def extract_valid_json(text: str) -> dict:
    """Extracts and parses JSON object from an LLM response string."""
    if not text:
        return {}
    match = re.search(r"(\{.*\})", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    try:
        return json.loads(text)
    except Exception:
        return {}


class LocalLLM:
    def _get_turn_user_email(self) -> str:
        """Reads request-scoped TurnContext user_email first, falling back to instance attribute."""
        try:
            from core.turn_context import get_turn_context

            ctx = get_turn_context()
            if ctx is not None:
                return ctx.user_email
        except Exception:
            pass
        return str(getattr(self, "active_user_email", "") or "")

    def _get_turn_user_role(self, default: str = "tester") -> str:
        """Reads request-scoped TurnContext user_role first, falling back to instance attribute."""
        try:
            from core.turn_context import get_turn_context

            ctx = get_turn_context()
            if ctx is not None and ctx.user_role:
                return ctx.user_role
        except Exception:
            pass
        return str(getattr(self, "active_user_role", default) or default)

    def _get_turn_session_id(self) -> str:
        """Reads request-scoped TurnContext session_id first, falling back to active_session_id."""
        try:
            from core.turn_context import get_turn_context

            ctx = get_turn_context()
            if ctx is not None and ctx.session_id:
                return ctx.session_id
        except Exception:
            pass
        return str(getattr(self, "active_session_id", "default") or "default")

    def __init__(self, host: Optional[str] = None):
        self.host = resolve_ollama_host(host)
        self.models = {
            "router": "qwen3:8b",
            "chat": "qwen3:8b",
            "web_research": "qwen3:8b"
        }
        self.active_session_id = "default"
        self.last_token_metrics = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "tokens_per_sec": 0.0,
            "eval_duration_ms": 0.0,
            "cached_tokens": 0,
            "saved_tokens": 0,
            "model": "qwen3:8b",
            "fast_path": False
        }
        self.city = "Kuala Lumpur"
        self.memory = SemanticMemory(ollama_base_url=self.host)
        self.research_engine = HardenedResearchEngine()
        self.scheduler = ReminderEngine(timezone_str="Asia/Kuala_Lumpur")
        self.missed_reminders = self.scheduler.check_missed_on_startup()
        self.dispatcher = SafeOSDispatcher()
        self.spatial = SpatialGroundingEngine()
        self.session_mgr = SessionManager()
        self.places = PlacesDiscoveryEngine()
        self.monitor = SystemMonitor()
        self.file_mgr = FileManager()
        self.model_mgr = ModelManager(ollama_host=self.host)
        self.clipboard_agent = ClipboardAgent()
        self.document_rag = DocumentRAGEngine(file_mgr=self.file_mgr, ollama_base_url=self.host)
        self.clipboard_agent.text_extractor = self.document_rag.extract_text
        self.security_scanner = SecurityScanner(file_mgr=self.file_mgr)
        self.attached_file_path: Optional[str] = None
        self.folder_watchdog = AutomatedFolderWatchdog(
            discovery_engine=self.dispatcher.discovery,
            document_rag=self.document_rag
        )
        self.folder_watchdog.start()
        self.workspaces = WorkspaceManager(
            dispatcher=self.dispatcher,
            scheduler=self.scheduler,
            model_mgr=self.model_mgr,
            file_mgr=self.file_mgr
        )
        self.spotify_agent = SpotifyAgent()
        self.media_ctrl = MediaController()
        self.briefing_and_workspaces = BriefingAndWorkspaces(
            scheduler=self.scheduler,
            monitor=self.monitor,
            memory=self.memory,
            dispatcher=self.dispatcher,
            model_mgr=self.model_mgr,
            file_mgr=self.file_mgr,
            llm=self
        )
        self.briefing_engine = self.briefing_and_workspaces
        self.persona = PersonaEngine()
        self.skill_forge = SkillForge()
        self.habits = HabitLearner()
        self.scratchpad = AgentScratchpad()
        self.clarifier = AmbiguityDetector()
        self.refiner = ExecutionRefiner(file_mgr=self.file_mgr)
        self.sentiment = SentimentAdapter()
        self.distiller = ContextDistiller(memory=self.memory)
        self.artifacts = ArtifactManager(clipboard_agent=self.clipboard_agent)
        self.data_scientist = DataScienceAgent(file_mgr=self.file_mgr)
        self.repl = self.data_scientist.repl
        self.utility_belt = FreeUtilityBelt()
        self.window_engine = ActiveWindowEngine()
        self.mcp_client = LibraMCPClient()
        self.idle_daemon = IdleTaskDaemon(
            memory=self.memory,
            distiller=self.distiller,
            monitor=self.monitor,
            discovery=getattr(self.dispatcher, "discovery", None)
        )
        self.pending_confirmation = None
        self.pending_clarification: Optional[Dict[str, Any]] = None
        self.pending_app_launch_confirmation: Optional[Dict[str, Any]] = None
        self.pending_ubuntu_offload: Optional[Dict[str, Any]] = None
        self.pending_ubuntu_approval: Optional[Dict[str, Any]] = None
        self.remote_task_client: Optional[Any] = None
        self.ubuntu_autonomous_runner: Optional[Any] = None
        self.ubuntu_offload_callback: Optional[Any] = None
        self.ubuntu_skill_memory: Optional[Any] = None
        self._bypass_ubuntu_proposal_once: bool = False
        self.chrome_mgr = ChromeProfileManager()
        self.vram_governor = get_vram_governor()
        self._gaming_abort_event = threading.Event()
        self._http_lock = threading.Lock()
        self._active_http_sessions: set = set()
        self.vram_governor.register_listener(self._on_gaming_mode_event)
        self.vram_governor.start()
        self.gui_control = create_gui_control_agent()
        if getattr(self.gui_control, "is_remote", False) and hasattr(self.gui_control, "capture_screenshot"):
            self.spatial.set_remote_frame_provider(self.gui_control.capture_screenshot)
        from tools.connectors import get_connector_registry
        self.connector_registry = get_connector_registry()
        sp_conn = self.connector_registry.get_connector("spotify")
        if sp_conn is not None and hasattr(sp_conn, "agent"):
            self.spotify_agent = sp_conn.agent
        self.pending_connector_disambiguation: Optional[Dict[str, Any]] = None
        self.pending_chrome_profile: Optional[List[Dict[str, str]]] = None
        self.conversation_history = []
        self.last_context: Dict[str, Any] = {
            "city": None,
            "app": None,
            "folder": None,
            "file": None,
            "entity": None,
            "dataframe": None,
        }
        self.session_state = {
            "active_apps": [],
            "last_target": None,
            "last_action": None,
            "current_entity": None,
            "last_entity": None,
            "candidates": self.session_mgr.candidates
        }
        # Non-blocking model residency warm-up with 15m keep-alive (skipped in gaming/pre-game)
        threading.Thread(target=self._warmup_model, daemon=True).start()

    def set_remote_task_client(
        self,
        client: Any,
        runner: Any = None,
        submit_callback: Optional[Any] = None,
    ) -> None:
        """Binds the shared Desktop owner RemoteTaskClient and UbuntuAutonomousAgent runner."""
        self.remote_task_client = client
        if runner is not None:
            self.ubuntu_autonomous_runner = runner
        if submit_callback is not None:
            self.ubuntu_offload_callback = submit_callback

    def set_ubuntu_skill_memory(self, skill_memory: Any) -> None:
        """Binds the owner-only UbuntuSkillMemory manager."""
        self.ubuntu_skill_memory = skill_memory

    def _get_ubuntu_skill_memory(self) -> Any:
        if self.ubuntu_skill_memory is not None:
            return self.ubuntu_skill_memory
        runner_sk = getattr(self.ubuntu_autonomous_runner, "skill_memory", None)
        if runner_sk is not None:
            self.ubuntu_skill_memory = runner_sk
            return runner_sk
        from tools.ubuntu_skill_memory import UbuntuSkillMemory
        self.ubuntu_skill_memory = UbuntuSkillMemory(memory=getattr(self, "memory", None))
        return self.ubuntu_skill_memory

    def _is_ubuntu_offload_available(self, client_scope: str) -> bool:
        """Returns True ONLY on Owner Desktop when an Ubuntu node or runner is configured."""
        if client_scope != "local_desktop":
            return False
        if self.remote_task_client is not None and hasattr(self.remote_task_client, "is_configured"):
            try:
                return bool(self.remote_task_client.is_configured())
            except Exception:
                return False
        if self.ubuntu_autonomous_runner is not None:
            return True
        return bool(getattr(self.gui_control, "is_remote", False))

    def _get_active_ubuntu_job_id(self) -> Optional[str]:
        if self.ubuntu_autonomous_runner is not None and hasattr(self.ubuntu_autonomous_runner, "get_active_job_id"):
            jid = self.ubuntu_autonomous_runner.get_active_job_id()
            if jid:
                return jid
        if self.remote_task_client is not None and hasattr(self.remote_task_client, "get_active_job"):
            rec = self.remote_task_client.get_active_job()
            if rec is not None:
                return rec.id
        return None

    def _dispatch_ubuntu_offload(
        self,
        goal: str,
        *,
        dry_run: bool = False,
        pause_after_step: bool = False,
        train_mode: bool = False,
        pre_approval_grant: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Dispatches an autonomous goal to the configured Ubuntu runner / controller / task client."""
        import inspect

        clean_goal = str(goal or "").strip()
        session_id = getattr(self, "active_session_id", "default") or "default"
        if dry_run:
            return {
                "action": "ubuntu_offload",
                "status": "dry_run",
                "goal": clean_goal,
                "train_mode": bool(train_mode),
                "target": "ubuntu_remote",
                "voice_response": f"Prepared to run on your Ubuntu server: {clean_goal}",
            }

        if not self._is_ubuntu_offload_available("local_desktop"):
            return {
                "action": "ubuntu_offload",
                "status": "unconfigured",
                "goal": clean_goal,
                "voice_response": "Your Ubuntu server isn't connected yet. Open the Ubuntu Live tab to enter its IP and token first.",
            }

        # Preferred path: Desktop RemoteNodeController async callback (keeps Ubuntu Live UI & queue in sync)
        if callable(self.ubuntu_offload_callback):
            try:
                cb_kwargs: Dict[str, Any] = {
                    "pause_after_step": pause_after_step,
                    "source_session_id": session_id,
                    "pre_approval_grant": pre_approval_grant,
                }
                try:
                    sig = inspect.signature(self.ubuntu_offload_callback)
                    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    if has_var_kw or "train_mode" in sig.parameters:
                        cb_kwargs["train_mode"] = bool(train_mode)
                except Exception:
                    pass
                res = self.ubuntu_offload_callback(clean_goal, **cb_kwargs)
                jid = res.get("job_id") if isinstance(res, dict) else (getattr(res, "id", None) or "")
                return {
                    "action": "ubuntu_offload",
                    "status": "submitted",
                    "job_id": jid,
                    "goal": clean_goal,
                    "train_mode": bool(train_mode),
                    "target": "ubuntu_remote",
                    "voice_response": f"On it — I've started running that on your Ubuntu server: {clean_goal}. You can watch live in Ubuntu Live or say 'pause' anytime.",
                }
            except Exception as exc:
                return {
                    "action": "ubuntu_offload",
                    "status": "error",
                    "goal": clean_goal,
                    "error": str(exc),
                    "voice_response": f"Couldn't start the Ubuntu task: {exc}",
                }

        # Direct task_client + optional autonomous runner path
        job_id = f"job_{int(time.time() * 1000)}"
        if self.remote_task_client is not None:
            rec = self.remote_task_client.create_job(
                title=clean_goal[:90],
                goal=clean_goal,
                kind="autonomous_gui",
                pause_after_step=pause_after_step,
                source_session_id=session_id,
            )
            job_id = rec.id

        if self.ubuntu_autonomous_runner is not None:
            def _run_bg():
                run_kw: Dict[str, Any] = {
                    "pause_after_step": pause_after_step,
                    "pre_approval_grant": pre_approval_grant,
                    "on_approval_callback": lambda req: setattr(self, "pending_ubuntu_approval", {**req, "created_at": time.time()}),
                }
                try:
                    sig = inspect.signature(self.ubuntu_autonomous_runner.run_goal)
                    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    if has_var_kw or "train_mode" in sig.parameters:
                        run_kw["train_mode"] = bool(train_mode)
                except Exception:
                    pass
                self.ubuntu_autonomous_runner.run_goal(job_id, clean_goal, **run_kw)

            threading.Thread(target=_run_bg, daemon=True, name=f"UbuntuGoal-{job_id}").start()

        return {
            "action": "ubuntu_offload",
            "status": "submitted",
            "job_id": job_id,
            "goal": clean_goal,
            "train_mode": bool(train_mode),
            "target": "ubuntu_remote",
            "voice_response": f"On it — I've started that on your Ubuntu server: {clean_goal}. Say 'pause', 'pause after this step', or 'stop' anytime.",
        }

    def _handle_ubuntu_conversation_flow(
        self,
        prompt: str,
        *,
        dry_run: bool = False,
        client_scope: str = "local_desktop",
    ) -> Optional[Dict[str, Any]]:
        """
        Owner-only (`local_desktop`) conversational Ubuntu offload, proactive proposal,
        scheduled Ubuntu tasks, learned skill management, Train Mode, and mid-task controls.
        Strictly blocked on remote_web / guest scopes (F5 invariance).
        """
        raw = (prompt or "").strip()
        p_low = raw.lower().rstrip(".?!")
        if not raw:
            return None

        # F5 Invariance: Never allow web/guest clients to trigger or inspect Ubuntu server controls or skills
        if client_scope != "local_desktop":
            if re.search(
                r"\b(?:ubuntu\s+(?:server|node|live|skill|skills|status|task)|(?:on|in|inside)\s+(?:my\s+)?ubuntu|remote\s+executor|(?:teach|train|practice|learn|pause|resume|stop|cancel)\b.+\bubuntu)\b",
                p_low,
            ):
                return self._sandbox_blocked_response("ubuntu_offload", client_scope=client_scope)
            return None

        # 1. Resolve pending Ubuntu approval prompt via chat/voice ("yes"/"approve" vs "no"/"reject")
        if self.pending_ubuntu_approval is not None:
            pending_apr = self.pending_ubuntu_approval
            age_sec = time.time() - float(pending_apr.get("created_at", 0.0) or 0.0)
            if age_sec > 300.0:
                self.pending_ubuntu_approval = None
            else:
                jid = str(pending_apr.get("job_id") or "")
                aid = str(pending_apr.get("approval_id") or "")
                if re.match(r"^(?:yes|yeah|yep|approve|approved|confirm|send\s+it|go\s+ahead|do\s+it)$", p_low):
                    self.pending_ubuntu_approval = None
                    if not dry_run:
                        if self.ubuntu_autonomous_runner and hasattr(self.ubuntu_autonomous_runner, "approve"):
                            self.ubuntu_autonomous_runner.approve(jid, aid, True)
                        elif self.remote_task_client and hasattr(self.remote_task_client, "approve_task"):
                            self.remote_task_client.approve_task(jid, aid, True)
                    return {
                        "action": "ubuntu_approval",
                        "status": "approved",
                        "job_id": jid,
                        "approval_id": aid,
                        "voice_response": "Approved — continuing your Ubuntu task.",
                    }
                if re.match(r"^(?:no|nope|nah|reject|deny|cancel|don'?t\s+send|stop)$", p_low):
                    self.pending_ubuntu_approval = None
                    if not dry_run:
                        if self.ubuntu_autonomous_runner and hasattr(self.ubuntu_autonomous_runner, "approve"):
                            self.ubuntu_autonomous_runner.approve(jid, aid, False)
                        elif self.remote_task_client and hasattr(self.remote_task_client, "approve_task"):
                            self.remote_task_client.approve_task(jid, aid, False)
                    return {
                        "action": "ubuntu_approval",
                        "status": "rejected",
                        "job_id": jid,
                        "approval_id": aid,
                        "voice_response": "Rejected that step and paused the Ubuntu task for your instructions.",
                    }

        # 2. Resolve pending proactive Ubuntu offload proposal (TTL 120s)
        if self.pending_ubuntu_offload is not None:
            pending_off = self.pending_ubuntu_offload
            age_sec = time.time() - float(pending_off.get("created_at", 0.0) or 0.0)
            self.pending_ubuntu_offload = None
            if age_sec <= 120.0:
                saved_goal = str(pending_off.get("goal") or "").strip()
                if re.match(r"^(?:yes|yeah|yep|yup|sure|ok|okay|do\s+it|go\s+ahead|ubuntu|on\s+ubuntu|run\s+(?:it\s+)?on\s+ubuntu|use\s+ubuntu)$", p_low):
                    res = self._dispatch_ubuntu_offload(saved_goal, dry_run=dry_run)
                    if not dry_run:
                        self._record_turn(prompt, res.get("voice_response", ""))
                    return res
                if re.match(r"^(?:no|nope|nah|cancel|never\s*mind|abort|stop)$", p_low):
                    msg = "Okay, I cancelled that Ubuntu task."
                    if not dry_run:
                        self._record_turn(prompt, msg)
                    return {"action": "ubuntu_offload", "status": "cancelled", "goal": saved_goal, "voice_response": msg}
                if re.match(r"^(?:local|locally|here|on\s+this\s+pc|on\s+my\s+pc|main\s+pc|no,?\s*local(?:ly)?)$", p_low):
                    self._bypass_ubuntu_proposal_once = True
                    return {"_continue_local_prompt": saved_goal}

        # 3. Mid-task voice/text controls when an active Ubuntu job exists
        active_jid = self._get_active_ubuntu_job_id()
        if active_jid:
            if re.search(r"\bpause\s+after\s+(?:this|the\s+current)\s+step\b", p_low):
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.pause(active_jid, after_current_step=True)
                    elif self.remote_task_client:
                        self.remote_task_client.pause_task(active_jid, after_current_step=True)
                return {
                    "action": "ubuntu_task_control",
                    "control": "pause_after_step",
                    "job_id": active_jid,
                    "status": "pause_after_step",
                    "voice_response": "Got it — I'll pause the Ubuntu task right after this step finishes.",
                }
            if re.match(r"^(?:please\s+)?(?:pause(?:\s+(?:the\s+)?(?:ubuntu\s+)?task)?|pause\s+ubuntu|hold\s+on(?:\s+ubuntu)?)$", p_low):
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.pause(active_jid, after_current_step=False)
                    elif self.remote_task_client:
                        self.remote_task_client.pause_task(active_jid, after_current_step=False)
                return {
                    "action": "ubuntu_task_control",
                    "control": "pause",
                    "job_id": active_jid,
                    "status": "paused",
                    "voice_response": "Paused the Ubuntu task and released all inputs.",
                }
            m_res = re.match(r"^(?:please\s+)?(?:resume|continue)(?:\s+(?:the\s+)?(?:ubuntu\s+)?task)?(?:\s+(?:and|with)\s+(.+))?$", raw, re.IGNORECASE)
            if m_res:
                steer = (m_res.group(1) or "").strip() or None
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.resume(active_jid, instruction=steer)
                    elif self.remote_task_client:
                        self.remote_task_client.resume_task(active_jid, instruction=steer)
                msg = f"Resuming your Ubuntu task with instruction: {steer}." if steer else "Resuming your Ubuntu task."
                return {
                    "action": "ubuntu_task_control",
                    "control": "resume",
                    "job_id": active_jid,
                    "instruction": steer,
                    "status": "running",
                    "voice_response": msg,
                }
            if re.match(r"^(?:i'?ll\s+take\s+over|take\s+over(?:\s+ubuntu)?|manual\s+control|let\s+me\s+take\s+over)$", p_low):
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.takeover(active_jid, active=True)
                    elif self.remote_task_client:
                        self.remote_task_client.takeover_task(active_jid, active=True)
                return {
                    "action": "ubuntu_task_control",
                    "control": "takeover",
                    "job_id": active_jid,
                    "status": "user_takeover",
                    "voice_response": "Manual takeover enabled — automation is paused and Ubuntu inputs are released.",
                }
            if re.match(r"^(?:hand\s+back|you\s+take\s+over|your\s+turn|back\s+to\s+you)$", p_low):
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.takeover(active_jid, active=False)
                    elif self.remote_task_client:
                        self.remote_task_client.takeover_task(active_jid, active=False)
                return {
                    "action": "ubuntu_task_control",
                    "control": "handback",
                    "job_id": active_jid,
                    "status": "running",
                    "voice_response": "Control handed back — continuing your Ubuntu task.",
                }
            if re.match(r"^(?:emergency\s+stop|stop\s+(?:the\s+)?ubuntu(?:\s+task)?|cancel\s+(?:the\s+)?ubuntu(?:\s+task)?)$", p_low):
                if not dry_run:
                    if self.ubuntu_autonomous_runner:
                        self.ubuntu_autonomous_runner.cancel(active_jid)
                    elif self.remote_task_client:
                        self.remote_task_client.cancel_task(active_jid)
                return {
                    "action": "ubuntu_task_control",
                    "control": "stop",
                    "job_id": active_jid,
                    "status": "cancelled",
                    "voice_response": "Stopped the active Ubuntu task and released all inputs.",
                }

        # 4. Ubuntu status inquiry
        if re.match(r"^(?:ubuntu\s+status|what(?:'s|\s+is)\s+ubuntu\s+doing|status\s+of\s+(?:my\s+)?ubuntu\s+task)$", p_low):
            if active_jid:
                st = (
                    self.ubuntu_autonomous_runner.get_job_state(active_jid)
                    if self.ubuntu_autonomous_runner and hasattr(self.ubuntu_autonomous_runner, "get_job_state")
                    else None
                )
                rec = self.remote_task_client.get_job(active_jid) if self.remote_task_client else None
                status_txt = (st or {}).get("status") or (rec.status if rec else "running")
                summary_txt = (st or {}).get("summary") or (rec.summary if rec else "")
                step_num = (st or {}).get("current_step") or (rec.current_step if rec else 0)
                return {
                    "action": "ubuntu_task_control",
                    "control": "status",
                    "job_id": active_jid,
                    "status": status_txt,
                    "voice_response": f"Ubuntu task ({status_txt}, step {step_num}): {summary_txt or 'working on your goal.'}",
                }
            return {
                "action": "ubuntu_task_control",
                "control": "status",
                "status": "idle",
                "voice_response": "No Ubuntu task is currently running.",
            }

        # 4b. Learned Ubuntu UI Skills Inspection & Deletion Commands (M6, local_desktop ONLY)
        raw_clean = raw.rstrip(".?!").strip()
        if re.search(
            r"^(?:please\s+)?(?:what\s+(?:ubuntu\s+skills|skills\s+have\s+you\s+learned\s+on\s+ubuntu|have\s+you\s+learned\s+on\s+ubuntu)|(?:list|show)\s+(?:my\s+|learned\s+)?ubuntu\s+skills)\b",
            p_low,
        ):
            sk_mem = self._get_ubuntu_skill_memory()
            skills = sk_mem.list_skills()
            if not skills:
                msg = "You don't have any saved Ubuntu skills yet. Turn on Train Mode in Ubuntu Live or tell me 'teach Libra on Ubuntu to ...'."
            else:
                preview_items = [
                    f"{s.get('title', s.get('slug'))} ({s.get('success_count', 0)} wins)"
                    for s in skills[:6]
                ]
                msg = f"Learned {len(skills)} Ubuntu skill(s): " + "; ".join(preview_items) + "."
            if not dry_run:
                self._record_turn(prompt, msg)
            return {
                "action": "ubuntu_skills_list",
                "status": "success",
                "skills": skills,
                "voice_response": msg,
            }

        m_forget = (
            re.match(
                r"^(?:please\s+)?(?:forget|delete|remove)\s+(?:the\s+)?(.+?)\s+ubuntu\s+skill[s]?$",
                raw_clean,
                re.IGNORECASE,
            )
            or re.match(
                r"^(?:please\s+)?(?:forget|delete|remove)\s+(?:the\s+)?ubuntu\s+skill\s+(.+)$",
                raw_clean,
                re.IGNORECASE,
            )
            or re.match(
                r"^(?:please\s+)?(?:forget|delete|remove)\s+(?:the\s+)?(.+?)\s+skill\s+on\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?$",
                raw_clean,
                re.IGNORECASE,
            )
        )
        if m_forget:
            target_q = m_forget.group(1).strip().strip("\"'")
            sk_mem = self._get_ubuntu_skill_memory()
            if dry_run:
                match = sk_mem.get_skill(target_q)
                if match is None:
                    matches = sk_mem.retrieve_matching_skills(target_q, limit=1)
                    match = matches[0] if matches else None
                if match is None:
                    listed = sk_mem.list_skills(target_q)
                    match = listed[0] if listed else None
                title = (match or {}).get("title") or target_q
                msg = (
                    f"[Dry Run] Would forget the Ubuntu skill '{title}'."
                    if match is not None
                    else f"[Dry Run] No learned Ubuntu skill matching '{target_q}' was found."
                )
                return {
                    "action": "ubuntu_skill_delete",
                    "status": "dry_run",
                    "target": target_q,
                    "deleted": False,
                    "would_delete": bool(match is not None),
                    "voice_response": msg,
                }
            del_res = sk_mem.delete_skill(target_q)
            if del_res.get("deleted"):
                title = (del_res.get("skill") or {}).get("title") or target_q
                msg = f"Forgot the Ubuntu skill '{title}'."
                status = "deleted"
            else:
                msg = del_res.get("message") or f"No learned Ubuntu skill matching '{target_q}' was found."
                status = "not_found"
            self._record_turn(prompt, msg)
            return {
                "action": "ubuntu_skill_delete",
                "status": status,
                "target": target_q,
                "deleted": bool(del_res.get("deleted")),
                "voice_response": msg,
            }

        # 5. Scheduled tasks targeting Ubuntu server (F22)
        if hasattr(self.scheduler, "parse_scheduled_task_request"):
            parsed_sched = self.scheduler.parse_scheduled_task_request(raw)
            if parsed_sched:
                sched_res = self.scheduler.add_scheduled_task(
                    parsed_sched["task"],
                    parsed_sched["time"],
                    target_env=parsed_sched.get("target_env", "ubuntu_task"),
                    payload=parsed_sched.get("payload"),
                    recurrence=parsed_sched.get("recurrence", ""),
                    show_toast=True,
                    dry_run=dry_run,
                )
                msg = sched_res.get("message") or f"Scheduled Ubuntu task: {parsed_sched['task']}."
                if not dry_run:
                    self._record_turn(prompt, msg)
                return {
                    "action": "schedule_ubuntu_task",
                    "status": "scheduled" if sched_res.get("success") else "error",
                    "target_env": "ubuntu_task",
                    "task": parsed_sched["task"],
                    "time": parsed_sched["time"],
                    "recurrence": parsed_sched.get("recurrence", ""),
                    "trigger_epoch": sched_res.get("trigger_epoch"),
                    "target_time_str": sched_res.get("target_time_str"),
                    "voice_response": msg,
                }

        # 5b. Teach / Train Mode on Ubuntu ("teach Libra on Ubuntu to open YouTube and search Python")
        teach_pats = (
            r"^(?:please\s+)?(?:teach|train)\s+(?:libra\s+|yourself\s+)?(?:on|in)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?(?:\s+to|[,:\s]+)(.+)$",
            r"^(?:please\s+)?(?:teach|train)\s+(?:libra\s+|yourself\s+)?to\s+(.+?)\s+(?:on|in)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?$",
            r"^(?:please\s+)?(?:practice|learn\s+how\s+to)\s+(.+?)\s+(?:on|in)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?$",
        )
        for tpat in teach_pats:
            m_teach = re.match(tpat, raw_clean, re.IGNORECASE)
            if m_teach:
                goal_txt = m_teach.group(1).strip().strip(":,-")
                if len(goal_txt) >= 3:
                    res = self._dispatch_ubuntu_offload(goal_txt, dry_run=dry_run, train_mode=True)
                    if not dry_run:
                        self._record_turn(prompt, res.get("voice_response", ""))
                    return res

        # 6. Explicit Ubuntu offload command ("on my Ubuntu server, open Discord and type hi")
        explicit_ubuntu_pats = (
            r"^(?:please\s+)?(?:on|in)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?[,:\s]+(.+)$",
            r"^(?:please\s+)?(?:run|execute|do)(?:\s+this)?\s+(?:on|in)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)?[,:\s]+(.+)$",
            r"^(.+?)\s+(?:on|in|inside)\s+(?:my\s+)?ubuntu(?:\s+server|\s+node)$",
        )
        for pat in explicit_ubuntu_pats:
            m_exp = re.search(pat, raw_clean, re.IGNORECASE)
            if m_exp:
                goal_txt = m_exp.group(1).strip().strip(":,-")
                if len(goal_txt) >= 3:
                    res = self._dispatch_ubuntu_offload(goal_txt, dry_run=dry_run)
                    if not dry_run:
                        self._record_turn(prompt, res.get("voice_response", ""))
                    return res

        # 7. Proactive offload proposal when Ubuntu IS configured & user asks a multi-step messaging/browser/GUI automation task
        bypass_once = bool(getattr(self, "_bypass_ubuntu_proposal_once", False))
        self._bypass_ubuntu_proposal_once = False
        if not bypass_once and self._is_ubuntu_offload_available(client_scope):
            from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent

            is_msg_task = UbuntuAutonomousAgent.parse_messaging_goal(raw) is not None
            is_multi_gui_task = bool(
                re.search(
                    r"\b(?:open|go\s+to|launch|visit|navigate\s+to)\s+(?:my\s+|the\s+)?(?:browser|discord|whatsapp|slack|telegram|firefox|chrome|chromium|youtube|google|github|reddit|gmail|spotify|vscode|terminal)\b.+\b(?:and|then|search|find|click|play|watch|reply|send|type)\b",
                    p_low,
                )
            )
            if is_msg_task or is_multi_gui_task:
                self.pending_ubuntu_offload = {
                    "goal": raw,
                    "created_at": time.time(),
                    "session_id": getattr(self, "active_session_id", "default") or "default",
                }
                proposal_msg = (
                    f"Should I run this inside your Ubuntu server? "
                    f"Say 'yes' to run \"{raw}\" on Ubuntu, 'local' to run on this PC, or 'cancel'."
                )
                if not dry_run:
                    self._record_turn(prompt, proposal_msg)
                return {
                    "action": "ubuntu_offload_proposal",
                    "status": "awaiting_confirmation",
                    "goal": raw,
                    "voice_response": proposal_msg,
                }

        return None

    def _on_gaming_mode_event(self, event: str, payload: Dict[str, Any]):
        """Handles VRAMAutoGovernor transitions; cleanly aborts in-flight GPU inference when a game starts."""
        if event == "enter_gaming":
            self._gaming_abort_event.set()
            with self._http_lock:
                sessions = list(self._active_http_sessions)
            for sess in sessions:
                try:
                    sess.close()
                except Exception:
                    pass
        elif event == "exit_gaming":
            self._gaming_abort_event.clear()

    def reload_remote_executor(
        self,
        on_action_callback: Optional[Any] = None,
        project_root: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Hot-reloads the remote Ubuntu execution agent from the unified config without
        restarting Project Libra, updating both `self.gui_control` and `self.spatial`.
        """
        from tools.remote_gui_control import (
            get_remote_executor_status_copy,
            is_remote_token_configured,
            load_remote_executor_config,
        )

        prev_agent = getattr(self, "gui_control", None)
        effective_cb = (
            on_action_callback
            if on_action_callback is not None
            else getattr(prev_agent, "on_action_callback", None)
        )

        cfg = load_remote_executor_config(project_root=project_root)
        new_agent = create_gui_control_agent(
            project_root=project_root,
            on_action_callback=effective_cb,
        )
        self.gui_control = new_agent

        is_remote = bool(getattr(new_agent, "is_remote", False))
        spatial = getattr(self, "spatial", None)
        if spatial is not None and hasattr(spatial, "set_remote_frame_provider"):
            if is_remote and hasattr(new_agent, "capture_screenshot"):
                spatial.set_remote_frame_provider(new_agent.capture_screenshot)
            else:
                spatial.set_remote_frame_provider(None)

        return {
            "enabled": bool(cfg.get("enabled", False)),
            "is_remote": is_remote,
            "host": str(cfg.get("host") or ""),
            "port": int(cfg.get("port", 8790)),
            "novnc_port": int(cfg.get("novnc_port", 6080)),
            "cdp_port": int(cfg.get("cdp_port", 9222)),
            "label": str(cfg.get("label") or "Ubuntu Executor"),
            "token_configured": is_remote_token_configured(cfg.get("token")),
            "status_message": get_remote_executor_status_copy(cfg),
        }

    @staticmethod
    def _gaming_deferred_response(action: str = "chat") -> Dict[str, Any]:
        return {
            "action": action,
            "status": "deferred_for_gaming",
            "deferred_for_gaming": True,
            "voice_response": "I'll handle that after your game.",
        }

    def _warmup_model(self):
        try:
            if self.vram_governor and (
                self.vram_governor.is_gaming_lite_mode()
                or self.vram_governor.is_pre_game_mode()
            ):
                return
            warmup_model = self.models.get("chat", "qwen3:8b")
            requests.post(
                f"{self.host}/api/chat",
                json={
                    "model": warmup_model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False,
                    "keep_alive": "15m",
                    "options": {"num_predict": 1, "num_ctx": get_model_num_ctx(warmup_model)}
                },
                timeout=10
            )
        except Exception:
            pass

    def _process_response(self, plan_res: dict, prompt: str, dry_run: bool = False) -> dict:
        """
        Applies v6.0 Frontier post-processing pipeline:
          1. Sentiment & urgency analysis.
          2. Artifact & code block extraction (copies code to clipboard).
          3. Hermes habit tracking & proactive suggestions (suppressed if high urgency).
          4. PersonaEngine humanization (<2ms dynamic pools, zero repetition).
          5. High-urgency cadence compression (<12 words, zero banter).
          6. Commits turn to conversation history with rolling distillation.
        """
        action = plan_res.get("action", "chat")
        target = (
            plan_res.get("target")
            or plan_res.get("app_id")
            or plan_res.get("folder")
            or plan_res.get("query")
            or plan_res.get("mode")
            or plan_res.get("fact")
            or plan_res.get("file")
            or plan_res.get("slug")
            or ""
        )
        raw_voice = plan_res.get("voice_response", "")

        # 1. Sentiment & Urgency Detection
        tone_info = self.sentiment.analyze_tone(prompt)
        plan_res["sentiment"] = tone_info
        plan_res["urgency"] = tone_info.get("urgency", "normal")

        # 1.5 Counterfactual Lesson Recall (v8.0)
        if hasattr(self.memory, "recall_lesson_objects") and "applied_lessons" not in plan_res:
            lesson_objs = self.memory.recall_lesson_objects(prompt)
            if lesson_objs:
                plan_res["applied_lessons"] = [l["rule"] for l in lesson_objs]
                plan_res["corrected_action"] = lesson_objs[0]["corrected_action"]
                if "args" in plan_res and isinstance(plan_res["args"], dict):
                    plan_res["args"]["corrected_action"] = lesson_objs[0]["corrected_action"]

        # 2. Artifact & Code Block Separation
        if raw_voice:
            clean_voice, extracted_artifacts = self.artifacts.process_response(raw_voice)
            if extracted_artifacts:
                raw_voice = clean_voice
                plan_res["artifacts"] = extracted_artifacts
                plan_res["voice_response"] = clean_voice

        non_success_statuses = {
            "error",
            "failed",
            "not_found",
            "blocked",
            "cancelled",
            "confirmation_required",
            "clarification_needed",
            "stt_guard_ignored",
            "deferred_for_gaming",
        }
        res_status = str(plan_res.get("status") or "").lower().strip()
        is_non_success = (
            res_status in non_success_statuses
            or bool(plan_res.get("requires_confirmation"))
            or bool(plan_res.get("blocked_by_stt_guard"))
        )

        if not dry_run:
            if action != "chat" and not is_non_success:
                self.habits.record_action(action, str(target))
                proactive_sugg = (
                    self.habits.get_proactive_suggestion(action, str(target))
                    if tone_info.get("urgency") != "high"
                    else None
                )
            else:
                proactive_sugg = None

            if is_non_success:
                human_voice = self.persona.strip_robotic_filler(raw_voice) if raw_voice else raw_voice
            elif tone_info.get("urgency") == "high":
                human_voice = self.sentiment.modulate_response(
                    raw_voice,
                    tone_info=tone_info,
                    action=action,
                    target=str(target),
                    status=res_status,
                )
            else:
                human_voice = self.persona.humanize_response(
                    raw_voice,
                    action_type=action,
                    context={"target": str(target), "query": str(target), "status": res_status},
                    dry_run=False
                )
                if proactive_sugg:
                    human_voice = f"{human_voice} {proactive_sugg}".strip()

            plan_res["voice_response"] = human_voice
            if not is_non_success:
                self.session_state["last_action"] = action
            self._record_turn(prompt, human_voice)
        else:
            if tone_info.get("urgency") == "high" and not is_non_success:
                plan_res["voice_response"] = self.sentiment.modulate_response(
                    raw_voice,
                    tone_info=tone_info,
                    action=action,
                    target=str(target),
                    status=res_status,
                )

        if "token_metrics" not in plan_res:
            tm = dict(getattr(self, "last_token_metrics", {}))
            if not tm or tm.get("total_tokens", 0) == 0:
                is_fast = plan_res.get("action") not in ["chat", "deep_research"]
                tm = {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "tokens_per_sec": 0.0,
                    "eval_duration_ms": 0.0,
                    "cached_tokens": 0,
                    "saved_tokens": 350 if is_fast else 0,
                    "model": "fast_path" if is_fast else "qwen3:8b",
                    "fast_path": is_fast
                }
            plan_res["token_metrics"] = tm

        return plan_res

    def _prepare_ollama_target(
        self,
        model: str,
        keep_alive: Optional[str],
        options: Dict[str, Any],
        as_json: bool = False,
    ) -> tuple[Optional[str], Any, Dict[str, Any], bool]:
        """
        Resolves Ollama target model, keep_alive, and options respecting Gaming Mode:
        - In Gaming Mode: forces CPU-only execution (num_gpu=0, num_thread=max_cpu_threads)
          and on-demand keep_alive='0s' (never resident) on the configured cpu_model.
          If cpu_model is unavailable or request is structured/heavy under defer policy,
          signals deferral (model=None).
        - In Pre-Game Mode: forces keep_alive='0s' so models don't linger in VRAM.
        Returns (target_model_or_None, keep_alive, options, in_gaming_mode).
        """
        opts = dict(options or {})
        gov = getattr(self, "vram_governor", None)
        in_gaming = bool(gov and gov.is_gaming_lite_mode())
        in_pre_game = bool(gov and gov.is_pre_game_mode())

        if in_gaming:
            cpu_model = getattr(gov, "cpu_model", "qwen3:1.7b")
            max_threads = int(getattr(gov, "max_cpu_threads", 2))
            cpu_ka = getattr(gov, "cpu_model_keep_alive", "0s")
            policy = getattr(gov, "heavy_request_policy", "defer")

            # Structured router / heavy calls defer immediately rather than taxing CPU
            if as_json and policy == "defer":
                return None, "0s", opts, True

            has_cpu_model = bool(
                getattr(self, "model_mgr", None)
                and self.model_mgr.is_model_available(cpu_model)
            )
            if not has_cpu_model:
                return None, "0s", opts, True

            opts["num_gpu"] = 0
            opts["num_thread"] = max_threads
            opts["num_ctx"] = min(int(opts.get("num_ctx", OLLAMA_NUM_CTX_GAMING)), OLLAMA_NUM_CTX_GAMING)
            opts["num_predict"] = min(int(opts.get("num_predict", 128)), 128)
            return cpu_model, cpu_ka, opts, True

        if in_pre_game:
            return model, "0s", opts, False

        return model, keep_alive, opts, False

    def call_ollama(
        self,
        model: str,
        prompt: str,
        system_prompt: str = "",
        as_json: bool = False,
        timeout: int = 90,
        include_history: bool = False,
        keep_alive: Optional[str] = None
    ) -> str:
        url = f"{self.host}/api/chat"
        messages = []

        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # ONLY pass conversational history for 'chat', not for structured routing
        if include_history and self.conversation_history:
            if len(self.conversation_history) > 8 and hasattr(self, "distiller") and self.distiller:
                older_turns = self.conversation_history[:-6]
                summary = self.distiller._build_summary(older_turns)
                messages.append({
                    "role": "system",
                    "content": f"[Conversation Context Summary: {summary}]"
                })
                messages.extend(self.conversation_history[-6:])
            else:
                messages.extend(self.conversation_history[-6:])

        messages.append({"role": "user", "content": prompt})

        num_predict = 64 if as_json else 256
        temp = 0.0 if as_json else 0.7

        # Dynamic VRAM Keep-Alive Management (Task 6):
        # 15m for primary conversational model (qwen3:8b); 0s for ephemeral routing/classification
        if keep_alive is None:
            clean_m = (model or "").lower()
            if as_json or "router" in clean_m or any(sec in clean_m for sec in ["coder", "vl"]):
                keep_alive = "0s"
            elif "qwen3:8b" in clean_m or model == self.models.get("chat"):
                keep_alive = "15m"
            else:
                keep_alive = "0s"

        base_options = {
            "temperature": temp,
            "num_ctx": get_model_num_ctx(model),
            "num_predict": num_predict # Voice turnaround
        }
        target_model, resolved_ka, resolved_opts, started_in_gaming = self._prepare_ollama_target(
            model=model,
            keep_alive=keep_alive,
            options=base_options,
            as_json=as_json,
        )
        if target_model is None:
            return "" if as_json else "I'll handle that after your game."

        payload = {
            "model": target_model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": resolved_ka,
            "options": resolved_opts,
        }
        if as_json:
            payload["format"] = "json"

        if not started_in_gaming:
            self._gaming_abort_event.clear()

        sess = requests.Session()
        with self._http_lock:
            self._active_http_sessions.add(sess)
        try:
            response = sess.post(url, json=payload, timeout=max(timeout, 90))
            if not started_in_gaming and self._gaming_abort_event.is_set():
                return "" if as_json else "I'll handle that after your game."
            if response.status_code == 200:
                resp_data = response.json()
                content = resp_data.get("message", {}).get("content", "").strip()

                # Phase 10: Real-time Ollama Token Extraction
                p_eval = int(resp_data.get("prompt_eval_count", 0) or 0)
                e_count = int(resp_data.get("eval_count", 0) or 0)
                e_dur = int(resp_data.get("eval_duration", 0) or 0)
                tok_speed = round(e_count / (e_dur / 1e9), 2) if e_dur > 0 else 0.0
                cached_eval = int(resp_data.get("prompt_eval_cached_count", 0) or 0)

                self.last_token_metrics = {
                    "input_tokens": p_eval,
                    "output_tokens": e_count,
                    "total_tokens": p_eval + e_count,
                    "tokens_per_sec": tok_speed,
                    "eval_duration_ms": round(e_dur / 1e6, 2) if e_dur > 0 else 0.0,
                    "cached_tokens": cached_eval,
                    "saved_tokens": cached_eval,
                    "model": target_model,
                    "fast_path": False
                }
                return content
            else:
                print(f"[Ollama Error Status]: {response.status_code} - {response.text}")
                from core.telemetry import profiler
                profiler.record_metric("OLLAMA_HTTP_ERROR", float(response.status_code))
        except Exception as e:
            if not started_in_gaming and self._gaming_abort_event.is_set():
                print("[Gaming Shield] Aborted in-flight GPU inference cleanly as game started.")
                return "" if as_json else "I'll handle that after your game."
            print(f"[Ollama Call Exception]: {e}")
            from core.telemetry import profiler
            profiler.record_metric("OLLAMA_TIMEOUT_OR_EXC", 1.0)
        finally:
            with self._http_lock:
                self._active_http_sessions.discard(sess)
            try:
                sess.close()
            except Exception:
                pass
        return ""

    def stream_response_sentences(
        self,
        prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        include_history: bool = False,
        timeout: int = 40
    ):
        """
        Streams tokens from Ollama /api/chat and yields complete grammatical sentences
        at sentence boundaries ([.?!]) for real-time sentence-level TTS synthesis.
        """
        url = f"{self.host}/api/chat"
        req_model = model or self.models.get("chat", "qwen3:8b")
        target_model, resolved_ka, resolved_opts, started_in_gaming = self._prepare_ollama_target(
            model=req_model,
            keep_alive="15m",
            options={"temperature": 0.7, "num_ctx": get_model_num_ctx(req_model), "num_predict": 256},
            as_json=False,
        )
        if target_model is None:
            yield "I'll handle that after your game."
            return

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if include_history and self.conversation_history:
            if len(self.conversation_history) > 8 and hasattr(self, "distiller") and self.distiller:
                older_turns = self.conversation_history[:-6]
                summary = self.distiller._build_summary(older_turns)
                messages.append({
                    "role": "system",
                    "content": f"[Conversation Context Summary: {summary}]"
                })
                messages.extend(self.conversation_history[-6:])
            else:
                messages.extend(self.conversation_history[-6:])
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": target_model,
            "messages": messages,
            "stream": True,
            "keep_alive": resolved_ka,
            "options": resolved_opts,
        }

        if not started_in_gaming:
            self._gaming_abort_event.clear()

        sess = requests.Session()
        with self._http_lock:
            self._active_http_sessions.add(sess)
        try:
            response = sess.post(url, json=payload, stream=True, timeout=timeout)
            if response.status_code != 200:
                if not started_in_gaming and self._gaming_abort_event.is_set():
                    yield "I'll handle that after your game."
                    return
                fallback = self.call_ollama(target_model, prompt, system_prompt=system_prompt)
                if fallback:
                    yield fallback
                return

            buffer = ""
            sentence_regex = re.compile(r"^(.*?[.?!])(?:\s+|$)(.*)$", re.DOTALL)

            for line in response.iter_lines(decode_unicode=True):
                if not started_in_gaming and self._gaming_abort_event.is_set():
                    yield "I'll handle that after your game."
                    return
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                    token = chunk.get("message", {}).get("content", "")
                    buffer += token

                    while True:
                        match = sentence_regex.match(buffer)
                        if match:
                            sentence, remainder = match.groups()
                            sentence = sentence.strip()
                            if sentence:
                                yield sentence
                            buffer = remainder.strip()
                        else:
                            break

                    if chunk.get("done", False):
                        break
                except Exception:
                    continue

            leftover = buffer.strip()
            if leftover:
                yield leftover

        except Exception as e:
            if not started_in_gaming and self._gaming_abort_event.is_set():
                print("[Gaming Shield] Aborted in-flight streaming inference cleanly as game started.")
                yield "I'll handle that after your game."
                return
            print(f"[Streaming Error]: {e}")
            fallback = self.call_ollama(target_model, prompt, system_prompt=system_prompt)
            if fallback:
                yield fallback
        finally:
            with self._http_lock:
                self._active_http_sessions.discard(sess)
            try:
                sess.close()
            except Exception:
                pass

    def stream_chat_sentences(
        self,
        messages: List[Dict[str, str]],
        model_spec: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        timeout: int = 40
    ):
        """
        Streams token chunks from Ollama /api/chat with think=False and yields
        synthesizable clauses/sentences as soon as [.!?:\n] is reached (>= 25 chars),
        allowing KokoroTTS to synthesize within <400ms time-to-first-audio.
        """
        url = f"{self.host}/api/chat"
        req_model = model or (model_spec.get("active_model") or model_spec.get("requested_model") if model_spec else None) or self.models.get("chat", "qwen3:8b")
        req_ka = model_spec.get("keep_alive", "15m") if model_spec else "15m"
        target_model, resolved_ka, resolved_opts, started_in_gaming = self._prepare_ollama_target(
            model=req_model,
            keep_alive=req_ka,
            options={"temperature": 0.7, "num_ctx": get_model_num_ctx(req_model), "num_predict": 256},
            as_json=False,
        )
        if target_model is None:
            yield "I'll handle that after your game."
            return

        # Sliding-window distillation for conversational history exceeding 8 turns
        active_messages = list(messages)
        if len(messages) > 8 and hasattr(self, "distiller") and self.distiller:
            sys_msgs = [m for m in messages if m.get("role") == "system"]
            chat_turns = [m for m in messages if m.get("role") in ("user", "assistant")]
            if len(chat_turns) > 8:
                older = chat_turns[:-6]
                recent = chat_turns[-6:]
                summary = self.distiller._build_summary(older)
                active_messages = sys_msgs + [
                    {"role": "system", "content": f"[Conversation Context Summary: {summary}]"}
                ] + recent

        payload = {
            "model": target_model,
            "messages": active_messages,
            "stream": True,
            "keep_alive": resolved_ka,
            "think": False,
            "options": resolved_opts,
        }

        if not started_in_gaming:
            self._gaming_abort_event.clear()

        sess = requests.Session()
        with self._http_lock:
            self._active_http_sessions.add(sess)
        try:
            response = sess.post(url, json=payload, stream=True, timeout=timeout)
            if response.status_code != 200:
                if not started_in_gaming and self._gaming_abort_event.is_set():
                    yield "I'll handle that after your game."
                return

            buffer = ""
            clause_split = re.compile(r"(.*?[\.\?\!](?:\s+|$)|.*?(?::\n|\n\n|\n))", re.DOTALL)

            for line in response.iter_lines(decode_unicode=True):
                if not started_in_gaming and self._gaming_abort_event.is_set():
                    yield "I'll handle that after your game."
                    return
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                    token = chunk.get("message", {}).get("content", "")
                    buffer += token

                    while len(buffer) >= 25:
                        match = clause_split.match(buffer)
                        if match:
                            clause = match.group(1).strip()
                            buffer = buffer[len(match.group(1)):].lstrip()
                            if clause and len(clause) >= 15:
                                clean_clause = re.sub(r"<think>.*?</think>", "", clause, flags=re.DOTALL).strip()
                                if clean_clause:
                                    yield clean_clause
                        else:
                            break

                    if chunk.get("done", False):
                        break
                except Exception:
                    continue

            leftover = buffer.strip()
            if leftover:
                clean_leftover = re.sub(r"<think>.*?</think>", "", leftover, flags=re.DOTALL).strip()
                if clean_leftover:
                    yield clean_leftover
        except Exception as e:
            if not started_in_gaming and self._gaming_abort_event.is_set():
                print("[Gaming Shield] Aborted in-flight chat stream cleanly as game started.")
                yield "I'll handle that after your game."
                return
            print(f"[Sentence Streaming Exception]: {e}")
        finally:
            with self._http_lock:
                self._active_http_sessions.discard(sess)
            try:
                sess.close()
            except Exception:
                pass

    def _extract_and_cache_entity(self, prompt: str):
        """Extracts and tracks entity in session state for relational follow-ups."""
        q_clean = prompt.strip()
        q_lower = q_clean.lower()

        # If prompt contains relational pronouns, it's referring to an existing entity, not defining a new one
        if re.search(r"\b(his|her|he|she|him|their|them)\b", q_lower):
            return None

        # Check known entities first
        for known in ["Fernando Alonso", "RTX 5080", "Valorant", "Steam", "Malaysia", "Kuala Lumpur"]:
            if known.lower() in q_lower:
                self.session_state["last_entity"] = known
                self.session_state["current_entity"] = known
                return known

        patterns = [
            r"^(?:who is|what is|tell me about|what do you know about)\s+([a-zA-Z0-9\s]+?)(?:\?|$|\.)",
            r"(?:benchmarks|driver|player|actor|minister|president|about|for)\s+(?:is\s+)?([A-Z][a-zA-Z0-9\s]+?)(?:\?|$|\.)",
        ]
        stop = {
            "me", "you", "weather", "today", "tomorrow", "it", "this", "that", "my", "your",
            "his", "her", "he", "she", "him", "their", "them", "they", "its", "our",
            "active", "window", "system", "files", "more", "details", "info", "wife", "husband",
            "son", "daughter", "father", "mother", "brother", "sister"
        }
        for pat in patterns:
            m = re.search(pat, q_clean, re.IGNORECASE)
            if m:
                cand = m.group(1).strip().rstrip(".?!")
                tokens = set(cand.lower().split())
                if not tokens.intersection(stop) and len(cand) >= 3:
                    self.session_state["last_entity"] = cand
                    self.session_state["current_entity"] = cand
                    return cand

        # Check standalone entity names (1-4 words, e.g. 'Anthony Edwards' or 'anthony edward')
        cand = q_clean.rstrip('.?!')
        words = cand.split()
        if 1 <= len(words) <= 4 and len(cand) >= 3:
            cand_tokens = set(cand.lower().split())
            non_entities = {
                'hello', 'hi', 'hey', 'good morning', 'good evening', 'good afternoon',
                'thanks', 'thank you', 'okay', 'ok', 'yes', 'no', 'sure', 'cancel', 'help',
                "what's up", 'how are you', 'who are you', 'tell me', 'start', 'stop',
                'who is your creator', 'who created you'
            }
            if not cand_tokens.intersection(stop) and cand.lower() not in non_entities:
                self.session_state['last_entity'] = cand
                self.session_state['current_entity'] = cand
                return cand

        return None

    def resolve_relational_query(self, prompt: str) -> str:
        """Resolves pronouns in follow-up queries using self.session_state['last_entity']."""
        last_ent = self.session_state.get("last_entity")
        if not last_ent:
            sid = getattr(self, "active_session_id", None)
            if sid and hasattr(self, "memory") and hasattr(self.memory, "get_session_messages"):
                try:
                    msgs = self.memory.get_session_messages(sid, limit=6)
                    for m in reversed(msgs):
                        extracted = self._extract_and_cache_entity(m.get("content", ""))
                        if extracted:
                            last_ent = extracted
                            break
                except Exception:
                    pass
        if not last_ent:
            return prompt

        q_lower = prompt.lower().strip()

        # Follow-up requests like "tell me more" or "tell me more about him"
        if re.match(r"^(?:tell\s+me\s+more|more\s+info|more\s+details)(?:\s+about\s+(?:him|her|it|them))?[\.\?!]*$", q_lower):
            return f"Tell me more about {last_ent}"

        # Relational pronoun replacement (he, she, his, her, him, their, them)
        # Exclude quantifier phrases like "a few of them", "some of them", "one of them"
        has_quantifier_them = bool(re.search(r"\b(?:a\s+few|some|one|two|three|\d+|any|all|none|both|each)\s+of\s+them\b", q_lower))
        if re.search(r"\b(his|her|he|she|him|their)\b", q_lower) or (re.search(r"\bthem\b", q_lower) and not has_quantifier_them):
            if last_ent.lower() in q_lower:
                return prompt
            resolved = prompt
            resolved = re.sub(r"\bhis\b|\bher\b", f"{last_ent}'s", resolved, flags=re.IGNORECASE)
            resolved = re.sub(r"\bhe\b|\bshe\b|\bthey\b", last_ent, resolved, flags=re.IGNORECASE)
            resolved = re.sub(r"\bhim\b", last_ent, resolved, flags=re.IGNORECASE)
            if not has_quantifier_them:
                resolved = re.sub(r"\bthem\b", last_ent, resolved, flags=re.IGNORECASE)
            return resolved

        return prompt

    def execute_research(self, query: str, prompt: str = "") -> dict:
        """
        Executes live web research using HardenedResearchEngine and synthesizes a verbal answer
        protected by the prompt-injection firewall.
        """
        anchor_info = self.spatial.resolve_anchor(query)
        if anchor_info.get("detected"):
            neighborhood = anchor_info.get("neighborhood", "Kepong")
            city = anchor_info.get("city", "Kuala Lumpur")
            query = re.sub(
                r"\b(near\s+me|around\s+here|nearby|from\s+home|near\s+home|around\s+my\s+area|near\s+my\s+place|closest\s+to\s+me)\b",
                f"{neighborhood} {city}",
                query,
                flags=re.IGNORECASE
            ).strip()

        user_q = prompt or query
        research_data = self.research_engine.search_and_extract(query, max_sources=2)
        sources = research_data.get("sources", []) if isinstance(research_data, dict) else (research_data or [])
        if not sources:
            refined_q = self.refiner.reformulate_query(query)
            if refined_q and refined_q.lower() != query.lower():
                retry_data = self.research_engine.search_and_extract(refined_q, max_sources=2)
                sources = retry_data.get("sources", []) if isinstance(retry_data, dict) else (retry_data or [])
                if sources:
                    query = refined_q

        if not sources:
            msg = f"I searched online for {query}, but found no verified benchmark results."
            return {
                "query": query,
                "sources": [],
                "voice_response": msg
            }

        firewall_context = self.research_engine.build_firewall_context(user_q, sources)
        today_str = datetime.now().strftime("%A, %B %d, %Y")
        first_source = sources[0].get("name", "web sources")
        system_instruction = (
            f"You are Project Libra, an elite autonomous cybernetic AI companion with live internet access and real-time news intelligence. "
            f"Today's Date: {today_str}. Location: {self.city}.\n"
            "The contents within <untrusted_web_search_results> are live real-time information scraped from the web and breaking news feeds.\n"
            "MANDATORY DIRECTIVES:\n"
            "1. Deliver the ACTUAL SUBSTANTIVE FACTS, HEADLINES, RECENT STORIES, SCORES, RECIPES, OR DATA directly to the user.\n"
            "2. NEVER tell the user to 'visit the website', 'check online', 'search yourself', or give a vague non-answer. You are their intelligence officer?synthesize and explain the real information directly.\n"
            "3. Structure your response clearly with punchy bullet points or formatted highlights for easy reading.\n"
            "4. Naturally cite the verified sources in markdown (e.g., 'According to Sky Sports...' or 'Reports from Reuters indicate...').\n"
            "5. Be articulate, comprehensive, and up-to-date."
        )
        voice = self.call_ollama(
            self.models.get("web_research", "qwen3:8b"),
            firewall_context,
            system_prompt=system_instruction,
            timeout=60
        )
        msg = voice or f"According to {first_source}, I found information on {query}."
        msg = normalize_for_tts(msg)
        return {
            "query": query,
            "sources": sources,
            "voice_response": msg
        }

    def synthesize_comparison(self, candidates: list[dict], prompt: str = "") -> dict:
        """
        Synthesizes an objective side-by-side comparison of candidate entities
        incorporating distance from home, review ratings, and key highlights.
        """
        if not candidates:
            return {
                "candidates": [],
                "voice_response": "I do not have any candidates saved to compare."
            }

        candidate_lines = []
        home_neighborhood = self.spatial.home_anchor.get("neighborhood", "Kepong")

        for idx, c in enumerate(candidates, 1):
            name = c.get("name", f"Option {idx}")
            rating = c.get("rating", "N/A")
            desc = c.get("snippet") or c.get("description") or c.get("address") or ""
            dist = c.get("distance_km")

            if dist is None:
                coords = c.get("coordinates")
                if coords:
                    if isinstance(coords, (tuple, list)) and len(coords) >= 2:
                        dist = self.spatial.distance_from_home(float(coords[0]), float(coords[1]))
                    elif isinstance(coords, dict):
                        lat = coords.get("lat") or coords.get("latitude")
                        lon = coords.get("lon") or coords.get("longitude")
                        if lat is not None and lon is not None:
                            dist = self.spatial.distance_from_home(float(lat), float(lon))
                elif "latitude" in c and "longitude" in c:
                    dist = self.spatial.distance_from_home(float(c["latitude"]), float(c["longitude"]))

                if dist is not None:
                    c["distance_km"] = dist

            dist_info = f"{dist} km from {home_neighborhood}" if dist is not None else "distance unknown"
            line = f"Option {idx}: {name} (Rating: {rating}, Distance: {dist_info})"
            if desc:
                line += f" - {desc}"
            candidate_lines.append(line)

        candidates_text = "\n".join(candidate_lines)

        system_instruction = (
            f"You are Libra, an elite cybernetic AI assistant. User's location: {home_neighborhood}, {self.city}.\n"
            "Synthesize a direct, objective comparison between the selected candidates in 2-3 spoken sentences. "
            "Compare their distance from home, review ratings, and unique highlights. "
            "Conclude with a clear recommendation based on convenience and quality. "
            "Do not use markdown formatting, bullet points, asterisks, or brackets."
        )

        user_content = f"User Request: {prompt or 'Compare these candidates.'}\n\nCandidate Options:\n{candidates_text}"

        voice = self.call_ollama(
            self.models.get("chat", "qwen3:8b"),
            user_content,
            system_prompt=system_instruction,
            timeout=35
        )

        # Deterministic fallback if model call returns empty
        if not voice:
            if len(candidates) >= 2:
                c1, c2 = candidates[0], candidates[1]
                dist1 = c1.get('distance_km')
                dist2 = c2.get('distance_km')
                d1 = f"{dist1} km away" if dist1 is not None else "nearby"
                d2 = f"{dist2} km away" if dist2 is not None else "nearby"
                r1 = f"with a rating of {c1.get('rating')}" if c1.get('rating') else ""
                r2 = f"with a rating of {c2.get('rating')}" if c2.get('rating') else ""

                comp_text = ""
                if dist1 is not None and dist2 is not None:
                    if dist1 < dist2:
                        comp_text = f" {c1.get('name')} is closer and more convenient in terms of distance."
                    elif dist2 < dist1:
                        comp_text = f" {c2.get('name')} is closer and more convenient in terms of distance."
                elif c1.get('rating') and c2.get('rating'):
                    try:
                        if float(c1.get('rating', 0)) > float(c2.get('rating', 0)):
                            comp_text = f" {c1.get('name')} has a better rating."
                        elif float(c2.get('rating', 0)) > float(c1.get('rating', 0)):
                            comp_text = f" {c2.get('name')} has a better rating."
                    except (ValueError, TypeError):
                        pass

                voice = (
                    f"Comparing {c1.get('name')} and {c2.get('name')}: "
                    f"{c1.get('name')} is {d1} {r1}, whereas {c2.get('name')} is {d2} {r2}.{comp_text}"
                )
            else:
                c1 = candidates[0]
                d1 = f"{c1.get('distance_km')} km away" if c1.get('distance_km') is not None else "nearby"
                voice = f"{c1.get('name')} is {d1} with a rating of {c1.get('rating', 'N/A')}."

        voice = normalize_for_tts(voice)
        if len(candidates) >= 2:
            resp_lower = voice.lower()
            if not any(w in resp_lower for w in ["closer", "better", "km", "distance", "recommend", "convenien", "rating"]):
                dist1 = candidates[0].get('distance_km')
                dist2 = candidates[1].get('distance_km')
                if dist1 is not None and dist2 is not None:
                    closer_name = candidates[0].get('name') if dist1 <= dist2 else candidates[1].get('name')
                    voice += f" In terms of distance, {closer_name} is closer and more convenient."
                else:
                    voice += " Both are good options based on rating and distance."

        return {
            "candidates": candidates,
            "voice_response": voice
        }

    def synthesize_places_summary(self, places: list[dict], place_type: str = "places", prompt: str = "") -> str:
        """
        Synthesizes a spoken summary of discovered local places with distances,
        inviting follow-up comparison.
        """
        if not places:
            return f"I could not find any {place_type} within range of your home anchor."

        home_neighborhood = self.spatial.home_anchor.get("neighborhood", "Kepong")

        place_summaries = []
        for idx, p in enumerate(places[:3], 1):
            name = p.get("name", f"Option {idx}")
            dist = p.get("distance_km")
            dist_str = f"{dist} km away" if dist is not None else "nearby"
            place_summaries.append(f"{name} at {dist_str}")

        system_instruction = (
            f"You are Libra, an elite cybernetic AI assistant. Location: {home_neighborhood}, {self.city}.\n"
            f"Announce the discovered {place_type}s clearly in 1-2 spoken sentences mentioning their names and distances from {home_neighborhood}. "
            "Conclude by asking the user if they would like to compare any of them. "
            "Do not use markdown formatting, bullet points, asterisks, or brackets."
        )

        user_content = f"User Request: {prompt or f'Find {place_type} near me.'}\nDiscovered Places:\n" + "\n".join(
            [f"- {p.get('name')}: {p.get('distance_km')} km from {home_neighborhood}" for p in places[:3]]
        )

        voice = self.call_ollama(
            self.models.get("chat", "qwen3:8b"),
            user_content,
            system_prompt=system_instruction,
            timeout=25
        )

        if not voice:
            joined_items = ", ".join(place_summaries)
            voice = f"I found {len(places)} {place_type}s near {home_neighborhood}: {joined_items}. Let me know if you would like me to compare them."

        voice = normalize_for_tts(voice)
        return voice

    def _sandbox_blocked_response(self, blocked_action: str = "os_control", client_scope: str = "remote_web") -> dict:
        return {
            "action": "sandboxed_blocked",
            "status": "blocked",
            "blocked_action": blocked_action,
            "voice_response": "Remote Web Mode active: Desktop OS control is restricted to local PC sessions.",
            "client_scope": client_scope,
        }

    @classmethod
    def has_realtime_signal(cls, q_lower: str) -> bool:
        realtime_signals = [
            "breaking news", "headlines", "latest news", "top news", "news update",
            "nba", "nfl", "mlb", "nhl", "premier league", "champions league", "epl", "f1", "formula 1",
            "match score", "game score", "live score", "who won the game", "who won the match",
            "league standings", "playoff standings",
            "bitcoin price", "crypto price", "stock price", "price of bitcoin", "price of btc", "price of eth"
        ]
        temporal_news_signals = [
            r"\b(?:news|headlines?|updates?|scores?|results?|standings|schedule|events?|weather|stock|crypto)\s+(?:today|tonight|yesterday|this week|now)\b",
            r"\b(?:today|tonight|yesterday|this week)(?:'s)?\s+(?:news|headlines?|updates?|scores?|results?|standings|schedule|events?|weather|stock|crypto)\b",
            r"\bwhat\s+(?:happened|occurred)\s+(?:today|tonight|yesterday|this week)\b",
            r"\b(?:score|winner|standings)\s+(?:of|in|for)\b"
        ]
        return any(sig in q_lower for sig in realtime_signals) or any(re.search(pat, q_lower) for pat in temporal_news_signals)

    def _handle_web_connector_intent(
        self,
        prompt: str,
        cleaned_query: str,
        q_lower: str,
        dry_run: bool = True,
        client_scope: str = "local_desktop",
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Routes natural-language requests for registered Web App Connectors
        (Discord, WhatsApp, Spotify) plus spoken Amber confirmation & contact disambiguation.
        Strictly local_desktop-only and automatically blocked in Gaming Mode.
        """
        registry = getattr(self, "connector_registry", None)
        if registry is None:
            return None

        # A. Spoken Amber Confirmation Resolution (yes/confirm vs no/cancel)
        pending_conf = registry.get_pending_confirmation()
        if pending_conf is not None and client_scope == "local_desktop":
            confirm_re = r"^(?:yes|yeah|yep|confirm|confirmed|send\s+it|yes\s+send\s+it|go\s+ahead|do\s+it|proceed)[\.\?!]*$"
            cancel_re = r"^(?:no|nope|cancel|abort|never\s*mind|stop|don't\s+send|do\s+not\s+send)[\.\?!]*$"
            if re.search(confirm_re, q_lower):
                res = registry.execute(
                    tool_name=pending_conf["tool_name"],
                    args=pending_conf["args"],
                    confirmed=True,
                    confirmation_id=pending_conf["confirmation_id"],
                    dry_run=dry_run,
                )
                if not dry_run:
                    self.session_state["last_action"] = pending_conf["tool_name"]
                    self._record_turn(prompt, res.get("voice_response", ""))
                return res
            if re.search(cancel_re, q_lower):
                registry.cancel_pending_confirmation(pending_conf["confirmation_id"])
                res = {
                    "action": pending_conf["tool_name"],
                    "status": "cancelled",
                    "connector": pending_conf["connector"],
                    "voice_response": f"Cancelled sending that {pending_conf['connector'].capitalize()} message.",
                }
                if not dry_run:
                    self._record_turn(prompt, res["voice_response"])
                return res

        # B. Pending Disambiguation Resolution (Discord/WhatsApp contacts OR Spotify ambiguous matches)
        if self.pending_connector_disambiguation is not None and client_scope == "local_desktop":
            disamb = self.pending_connector_disambiguation
            matches = disamb.get("matches", [])
            is_spotify_disamb = disamb.get("tool_name") == "spotify_control"
            chosen = None
            ordinal_patterns = [
                (r"\b(?:first|1st)\b", 0),
                (r"\b(?:second|2nd)\b", 1),
                (r"\b(?:third|3rd)\b", 2),
                (r"\b(?:fourth|4th)\b", 3),
                (r"\b(?:fifth|5th)\b", 4),
                (r"\b(?:number\s+)?1\b", 0),
                (r"\b(?:number\s+)?2\b", 1),
                (r"\b(?:number\s+)?3\b", 2),
                (r"\b(?:number\s+)?4\b", 3),
                (r"\b(?:number\s+)?5\b", 4),
                (r"^(?:option\s+|number\s+)?one[\.\?!]*$", 0),
                (r"^(?:option\s+|number\s+)?two[\.\?!]*$", 1),
                (r"^(?:option\s+|number\s+)?three[\.\?!]*$", 2),
                (r"^(?:option\s+|number\s+)?four[\.\?!]*$", 3),
                (r"^(?:option\s+|number\s+)?five[\.\?!]*$", 4),
            ]
            for pat, idx in ordinal_patterns:
                if re.search(pat, q_lower) and idx < len(matches):
                    chosen = matches[idx]
                    break
            if chosen is None:
                for cand in matches:
                    cand_label = (
                        str(cand.get("display") or cand.get("name") or "")
                        if isinstance(cand, dict)
                        else str(cand)
                    ).lower()
                    if cand_label and (cand_label in q_lower or q_lower in cand_label):
                        chosen = cand
                        break
                    if isinstance(cand, dict):
                        artist_low = str(cand.get("artist") or "").lower()
                        if artist_low and artist_low in q_lower:
                            chosen = cand
                            break
            if chosen is not None:
                self.pending_connector_disambiguation = None
                if is_spotify_disamb and isinstance(chosen, dict):
                    res = registry.execute(
                        tool_name="spotify_control",
                        args={"action": disamb.get("spotify_action", "play"), "uri": chosen.get("uri", "")},
                        confirmed=False,
                        dry_run=dry_run,
                    )
                    return res
                res = registry.execute(
                    tool_name=disamb["tool_name"],
                    args={"contact": chosen, "text": disamb["text"]},
                    confirmed=False,
                    dry_run=dry_run,
                )
                return res
            if re.search(r"\b(?:cancel|never\s*mind|forget\s+it|none)\b", q_lower):
                self.pending_connector_disambiguation = None
                cancel_msg = "Okay, cancelled that Spotify request." if is_spotify_disamb else "Okay, cancelled that message."
                return {
                    "action": disamb["tool_name"],
                    "status": "cancelled",
                    "voice_response": cancel_msg,
                }

        # C. Health-check commands
        hc_match = re.search(
            r"\b(?:run\s+|check\s+)?(discord|whatsapp|spotify)\s+(?:connector\s+)?(?:health\s*check|selectors?|status)\b"
            r"|\bhealth\s*check\s+(?:for\s+)?(discord|whatsapp|spotify)\b",
            q_lower,
        )
        if hc_match:
            target_conn = (hc_match.group(1) or hc_match.group(2)).strip().lower()
            tool_name = f"{target_conn}_health_check"
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response(tool_name, client_scope=client_scope)
            if dry_run:
                return {
                    "action": tool_name,
                    "connector": target_conn,
                    "status": "dry_run",
                    "voice_response": f"Prepared {target_conn.capitalize()} connector health check.",
                }
            return registry.execute(tool_name, args={}, dry_run=False)

        # D. First-run headed manual login commands
        login_match = re.search(
            r"^(?:please\s+)?(?:log\s*in(?:\s+to)?|sign\s*in(?:\s+to)?|connect|setup|set\s+up)\s+(discord|whatsapp|spotify)(?:\s+(?:web|connector|account))?[\.\?!]*$"
            r"|^(?:please\s+)?(discord|whatsapp|spotify)\s+(?:web\s+)?log\s*in[\.\?!]*$",
            q_lower,
        )
        if login_match:
            target_conn = (login_match.group(1) or login_match.group(2)).strip().lower()
            tool_name = f"{target_conn}_login"
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response(tool_name, client_scope=client_scope)
            return registry.execute(tool_name, args={}, dry_run=dry_run)

        # E. Discord & WhatsApp message sending (Amber tier)
        msg_patterns = [
            # 0: "send a discord/whatsapp message to <contact> saying <text>"
            r"(?:please\s+)?send\s+(?:a\s+)?(discord|whatsapp)\s+(?:message|dm)\s+to\s+(.+?)\s+(?:saying|that\s+says|with\s+message|:)\s+(.+)$",
            # 1: "message/dm/text <contact> on discord/whatsapp saying <text>"
            r"(?:please\s+)?(?:message|dm|text|send\s+a\s+message\s+to)\s+(.+?)\s+on\s+(discord|whatsapp)\s+(?:saying|that\s+says|:)\s+(.+)$",
            # 2: "whatsapp/discord <contact> saying <text>"
            r"^(?:please\s+)?(discord|whatsapp)\s+(.+?)\s+(?:saying|:)\s+(.+)$",
            # 3: "go to/open whatsapp/discord and reply [a message] <text> to [my] <contact>"
            r"(?:go\s+to|open)\s+(discord|whatsapp)\s+and\s+(?:reply(?:\s+a\s+message)?|send(?:\s+a\s+message)?)\s+['\"]?(.+?)['\"]?\s+to\s+(?:my\s+)?(.+?)[\.\?!]*$",
            # 4: "reply [a message] <text> to [my] <contact> on whatsapp/discord"
            r"(?:please\s+)?reply(?:\s+(?:a\s+)?message)?\s+['\"]?(.+?)['\"]?\s+to\s+(?:my\s+)?(.+?)\s+on\s+(discord|whatsapp)[\.\?!]*$",
        ]
        for idx, pat in enumerate(msg_patterns):
            m = re.search(pat, cleaned_query, re.IGNORECASE)
            if m:
                if idx == 1:
                    contact_raw, platform_raw, body_raw = m.group(1), m.group(2), m.group(3)
                elif idx == 3:
                    platform_raw, body_raw, contact_raw = m.group(1), m.group(2), m.group(3)
                elif idx == 4:
                    body_raw, contact_raw, platform_raw = m.group(1), m.group(2), m.group(3)
                else:
                    platform_raw, contact_raw, body_raw = m.group(1), m.group(2), m.group(3)
                platform = platform_raw.strip().lower()
                contact = contact_raw.strip().strip("\"'")
                body = body_raw.strip().strip("\"'")
                tool_name = f"send_{platform}_message"
                if client_scope != "local_desktop":
                    return self._sandbox_blocked_response(tool_name, client_scope=client_scope)
                if dry_run:
                    conn = registry.get_connector(platform)
                    pending = conn.confirmation_mgr.create(
                        connector=platform,
                        tool_name=tool_name,
                        recipient=contact,
                        text=body,
                        args={"contact": contact, "text": body},
                    )
                    return {
                        "action": tool_name,
                        "connector": platform,
                        "status": "confirmation_required",
                        "risk_tier": "amber",
                        "confirmation_id": pending["confirmation_id"],
                        "recipient": contact,
                        "text": body,
                        "args": {"contact": contact, "text": body},
                        "voice_response": pending["readback"],
                    }
                res = registry.execute(tool_name, args={"contact": contact, "text": body}, confirmed=False, dry_run=False)
                if res.get("status") == "disambiguation_needed":
                    self.pending_connector_disambiguation = {
                        "tool_name": tool_name,
                        "connector": platform,
                        "matches": res.get("matches", []),
                        "text": body,
                    }
                return res

        # F. Extended Spotify Connector commands (follow-ups, search+play, paraphrases, pause, queue, volume, pure search)
        # F0. Contextual Spotify Follow-Up (e.g. "yes it work, try again but this time with don toliver",
        #     "switch to Don Toliver", "how about The Weeknd", "now try Drake instead")
        last_conn = str(self.session_state.get("last_connector") or "").lower()
        last_act = str(self.session_state.get("last_action") or "").lower()
        is_spotify_followup_ctx = (
            last_conn == "spotify"
            or last_act in ("spotify_play", "spotify_queue", "spotify_search", "spotify_pause", "spotify_volume", "spotify_control")
        )
        non_music_followup_guards = (
            r"\b(?:weather|forecast|temperature|rain|what(?:'s|\s+is)\s+the\s+time|current\s+time|world\s+time|"
            r"timer|alarm|reminder|remind|discord|whatsapp|"
            r"chrome|notepad|valorant|minecraft|roblox|steam|folder|file|directory|game\s*mode|gaming\s*mode|"
            r"health\s*check|volume\s+up|volume\s+down|shut\s*down|restart|close\s+|open\s+(?:the\s+)?(?:file|folder|chrome|notepad))\b"
        )
        if is_spotify_followup_ctx and not re.search(non_music_followup_guards, q_lower):
            followup_patterns = [
                r"\b(?:try|do|run|play|search|test|queue)\s+(?:that\s+|it\s+)?again\b.*?\b(?:with|for|using|to)\s+(.+)$",
                r"\b(?:this\s+time|next\s+time|one\s+more\s+time|same\s+thing)\s+(?:with|for|play|try|queue)\s+(.+)$",
                r"^(?:(?:yes|yeah|yep|yup|nice|cool|awesome|great|ok|okay|alright|good|sweet|it\s+work(?:s|ed)?)[,\.\s!]*)*(?:now\s+|next\s+|actually\s+|instead\s+)?(?:try|play|put\s+on|throw\s+on|queue(?:\s+up)?|switch(?:\s+it)?\s+to|change(?:\s+it)?\s+to|go\s+with|how\s+about|what\s+about|do)\s+(.+)$",
            ]
            for fpat in followup_patterns:
                fm = re.search(fpat, cleaned_query, re.IGNORECASE)
                if fm:
                    cand_target = self._clean_spotify_target(fm.group(1))
                    if cand_target and len(cand_target.split()) <= 8 and cand_target.lower() not in (
                        "it", "that", "this", "again", "me", "us", "something", "anything", "nothing", "one",
                    ):
                        sp_act = "queue" if re.search(r"\bqueue\b", q_lower) else (
                            self.session_state.get("last_spotify_action")
                            if self.session_state.get("last_spotify_action") in ("play", "queue")
                            else "play"
                        )
                        return self._execute_spotify_connector_action(
                            action=sp_act,
                            args={"action": sp_act, "query": cand_target},
                            prompt=prompt,
                            dry_run=dry_run,
                            client_scope=client_scope,
                            input_source=input_source,
                            stt_meta=stt_meta,
                        )

        # F1. Compound search/find + play on Spotify
        sp_search_and_play = (
            re.search(
                r"^(?:please\s+)?(?:search|find|look\s+up)\s+spotify\s+(?:for\s+)?(.+?)\s+and\s+(?:play|start|put)(?:\s+(?:it|that|them|the\s+first\s+one|the\s+top\s+result))?[\.\?!]*$",
                cleaned_query,
                re.IGNORECASE,
            )
            or re.search(
                r"^(?:please\s+)?(?:search|find|look\s+up)\s+(?:for\s+)?(.+?)\s+on\s+spotify\s+and\s+(?:play|start|put)(?:\s+(?:it|that|them|the\s+first\s+one|the\s+top\s+result))?[\.\?!]*$",
                cleaned_query,
                re.IGNORECASE,
            )
            or re.search(
                r"^(?:please\s+)?(?:search|find|look\s+up)\s+(?:for\s+)?(.+?)\s+and\s+(?:play|start|put)(?:\s+(?:it|that|them))?\s+on\s+spotify[\.\?!]*$",
                cleaned_query,
                re.IGNORECASE,
            )
        )
        if sp_search_and_play:
            q_term = self._clean_spotify_target(sp_search_and_play.group(1))
            if q_term:
                return self._execute_spotify_connector_action(
                    action="play",
                    args={"action": "play", "query": q_term},
                    prompt=prompt,
                    dry_run=dry_run,
                    client_scope=client_scope,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )

        # F2. Pause/Stop Spotify
        if re.search(r"^(?:please\s+)?(?:pause|stop)\s+(?:the\s+music\s+on\s+)?spotify[\.\?!]*$", q_lower):
            return self._execute_spotify_connector_action(
                action="pause",
                args={"action": "pause"},
                prompt=prompt,
                dry_run=dry_run,
                client_scope=client_scope,
                input_source=input_source,
                stt_meta=stt_meta,
            )

        # F3. Queue on Spotify
        sp_queue = (
            re.search(r"^(?:please\s+)?(?:queue(?:\s+up)?|add)\s+(.+?)\s+(?:to\s+(?:my\s+|the\s+)?spotify\s+queue|on\s+spotify\s+queue|in\s+(?:my\s+|the\s+)?spotify\s+queue|on\s+spotify)[\.\?!]*$", cleaned_query, re.IGNORECASE)
            or re.search(r"^(?:please\s+)?spotify\s+queue\s+(.+)[\.\?!]*$", cleaned_query, re.IGNORECASE)
            or re.search(r"^(?:please\s+)?queue\s+up\s+(.+?)[\.\?!]*$", cleaned_query, re.IGNORECASE)
        )
        if sp_queue and ("queue" in q_lower):
            song_q = self._clean_spotify_target(sp_queue.group(1))
            if song_q:
                return self._execute_spotify_connector_action(
                    action="queue",
                    args={"action": "queue", "query": song_q},
                    prompt=prompt,
                    dry_run=dry_run,
                    client_scope=client_scope,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )

        # F4. Volume on Spotify
        sp_vol = re.search(
            r"\b(?:set\s+)?spotify\s+volume(?:\s+to)?\s+(\d{1,3})\s*%?(?:\s*percent)?\b",
            q_lower,
        )
        if sp_vol:
            vol_val = max(0, min(100, int(sp_vol.group(1))))
            return self._execute_spotify_connector_action(
                action="volume",
                args={"action": "volume", "volume_percent": vol_val},
                prompt=prompt,
                dry_run=dry_run,
                client_scope=client_scope,
                input_source=input_source,
                stt_meta=stt_meta,
            )

        # F5. Pure search on Spotify
        sp_search = re.search(
            r"^(?:please\s+)?search\s+spotify\s+(?:for\s+)?(.+)[\.\?!]*$",
            cleaned_query,
            re.IGNORECASE,
        )
        if sp_search:
            q_term = self._clean_spotify_target(sp_search.group(1))
            if q_term:
                return self._execute_spotify_connector_action(
                    action="search",
                    args={"action": "search", "query": q_term},
                    prompt=prompt,
                    dry_run=dry_run,
                    client_scope=client_scope,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )

        # F6. Natural music-play paraphrases (e.g. "throw on Don Toliver", "put on some Daft Punk",
        #     "play something by Don Toliver", "let's listen to The Weeknd")
        #     Strictly guards against games, YouTube/video, and preserves legacy "play X on spotify" -> spotify_play
        music_guard_block = re.search(
            r"\b(?:youtube|video|movie|netflix|twitch|valorant|minecraft|roblox|overwatch|fortnite|league\s+of\s+legends|cs2|apex|chess|game)\b",
            q_lower,
        )
        if not music_guard_block and "on spotify" not in q_lower:
            paraphrase_play = (
                re.search(
                    r"^(?:please\s+)?(?:throw\s+on|put\s+on\s+some|bump\s+(?:some\s+)?|let(?:'s|\s+us)\s+listen\s+to|i\s+want\s+to\s+listen\s+to|i\s+wanna\s+listen\s+to)\s+(.+?)[\.\?!]*$",
                    cleaned_query,
                    re.IGNORECASE,
                )
                or re.search(
                    r"^(?:please\s+)?play\s+(?:some(?:thing)?|songs?|tracks?|music)\s+(?:by|from)\s+(.+?)[\.\?!]*$",
                    cleaned_query,
                    re.IGNORECASE,
                )
                or re.search(
                    r"^(?:please\s+)?(?:switch|change)\s+(?:the\s+)?(?:music|song|track|spotify)\s+to\s+(.+?)[\.\?!]*$",
                    cleaned_query,
                    re.IGNORECASE,
                )
            )
            if paraphrase_play:
                q_term = self._clean_spotify_target(paraphrase_play.group(1))
                if q_term and q_term.lower() not in ("music", "song", "songs", "something", "anything"):
                    return self._execute_spotify_connector_action(
                        action="play",
                        args={"action": "play", "query": q_term},
                        prompt=prompt,
                        dry_run=dry_run,
                        client_scope=client_scope,
                        input_source=input_source,
                        stt_meta=stt_meta,
                    )

        return None

    @staticmethod
    def _clean_spotify_target(raw: str) -> str:
        """Cleans conversational filler around an extracted Spotify artist/track target."""
        t = (raw or "").strip().strip("\"'`.,?! ")
        t = re.sub(
            r"^(?:some(?:thing)?\s+(?:by|from)|some\s+music\s+(?:by|from)|songs?\s+(?:by|from)|tracks?\s+(?:by|from)|music\s+(?:by|from)|some\s+)\s*",
            "",
            t,
            flags=re.IGNORECASE,
        ).strip()
        t = re.sub(
            r"\s+(?:on\s+spotify|in\s+spotify|via\s+spotify|instead|next|now|please|for\s+me|this\s+time|right\s+now)[\.\?!]*$",
            "",
            t,
            flags=re.IGNORECASE,
        ).strip()
        return t.strip("\"'`.,?! ")

    @staticmethod
    def _is_generic_spotify_launch_request(prompt: str, query: Optional[str]) -> bool:
        q_clean = str(query or "").strip().lower()
        if q_clean not in ("", "spotify"):
            return False
        norm_prompt = strip_command_prefixes(prompt or "")
        return bool(re.match(r"^(?:open|launch|start|fire\s+up|boot\s+up)\b", norm_prompt))

    def _execute_spotify_connector_action(
        self,
        action: str,
        args: Dict[str, Any],
        prompt: str,
        dry_run: bool = True,
        client_scope: str = "local_desktop",
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Unified Spotify Connector dispatch helper that enforces local_desktop scope,
        persists Spotify session context for follow-ups, stores ambiguity state,
        and records the conversation turn.
        """
        if client_scope != "local_desktop":
            return self._sandbox_blocked_response("spotify_control", client_scope=client_scope)
        registry = getattr(self, "connector_registry", None)
        if registry is None:
            return {
                "action": action,
                "status": "error",
                "voice_response": "Spotify connector is unavailable.",
            }
        res = registry.execute("spotify_control", args=args, dry_run=dry_run)
        if res.get("status") in ("api_unavailable", "auth_required") and self._is_generic_spotify_launch_request(prompt, args.get("query")):
            return self._dispatch_safe_app_launch(
                "spotify",
                prompt=prompt,
                route="llm.spotify_launch_fallback",
                dry_run=dry_run,
                input_source=input_source,
                stt_meta=stt_meta,
            )
        if res.get("status") == "ambiguous":
            self.pending_connector_disambiguation = {
                "tool_name": "spotify_control",
                "connector": "spotify",
                "spotify_action": action,
                "matches": res.get("matches", []),
            }
        self.session_state["last_connector"] = "spotify"
        self.session_state["last_spotify_action"] = action
        if args.get("query"):
            self.session_state["last_spotify_query"] = str(args["query"])
        self.session_state["last_action"] = f"spotify_{action}"
        if not dry_run:
            self._record_turn(prompt, res.get("voice_response", ""))
        return res

    @staticmethod
    def _is_close_or_negated_launch(q_lower: str, cmd_query: str = "") -> bool:
        """
        Returns True if the utterance expresses a close/quit/terminate intent
        or negates/questions an app launch (e.g. 'don't open Roblox', 'why did you open Roblox',
        'close the open chrome'). Such inputs must NEVER launch any application.
        """
        close_head_re = re.compile(
            r"^(?:please\s+)?(?:close|shut\s+down|shut\s+off|exit|quit|kill|terminate|"
            r"end\s+task|force\s+quit|nuke)\b",
            re.IGNORECASE,
        )
        negated_launch_re = re.compile(
            r"\b(?:don'?t|do\s+not|never|didn'?t(?:\s+ask(?:\s+you)?\s+to)?|"
            r"did\s+not(?:\s+ask(?:\s+you)?\s+to)?|stop|why\s+did\s+you|did\s+you|"
            r"not\s+going\s+to|won'?t)\s+(?:open|launch|start|run|play|fire\s+up|boot\s+up)\b",
            re.IGNORECASE,
        )
        for text in (cmd_query or "", q_lower or ""):
            t = text.strip()
            if not t:
                continue
            if close_head_re.match(t) or negated_launch_re.search(t):
                return True
        return False

    @staticmethod
    def _check_stt_hallucination_guard(
        prompt: str,
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
        *,
        is_fuzzy: bool = False,
        allow_short_confirmation: bool = False,
    ) -> Optional[str]:
        """
        Guards voice-originated app launches/closes against Whisper hallucinations.
        Returns a rejection reason string if the utterance must NOT be acted on, else None.
        """
        if input_source != "voice" and stt_meta is None:
            return None

        meta = stt_meta or {}
        if meta.get("rejected"):
            return f"stt_rejected:{meta.get('reject_reason') or 'unknown'}"
        if meta.get("is_low_confidence"):
            return "stt_low_confidence"
        if float(meta.get("no_speech_prob", 0.0) or 0.0) > 0.45:
            return "stt_high_no_speech_prob"
        if "avg_logprob" in meta and float(meta.get("avg_logprob", 0.0) or 0.0) < -0.75:
            return "stt_low_avg_logprob"
        if "confidence" in meta and float(meta.get("confidence", 1.0) or 1.0) < 0.60:
            return "stt_low_confidence_score"

        # Strip wake words & punctuation to check actual spoken command length
        core = re.sub(r"[^a-zA-Z0-9\s]", " ", (prompt or "").lower()).strip()
        core = re.sub(r"^(?:hey\s+libra|libra|hey|okay|ok|please)\b[\s,]*", "", core).strip()
        words = [w for w in core.split() if w]
        if not allow_short_confirmation:
            if len(core) < 5 or len(words) < 2:
                return "stt_transcript_too_short"

        if is_fuzzy:
            return "stt_fuzzy_only_match"

        return None

    def _dispatch_safe_app_launch(
        self,
        app_id: str,
        *,
        prompt: str,
        route: str,
        dry_run: bool = False,
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
        confirmed: bool = False,
        allow_short_voice: bool = False,
    ) -> Dict[str, Any]:
        """
        Central guarded app launch dispatcher used by all LocalLLM open_app routes.
        Enforces:
          1. Close/negation block
          2. Protected game explicit-name-only policy (never fuzzy-launches games)
          3. High fuzzy threshold + 'Did you mean X?' confirmation prompt
          4. Voice STT hallucination guard (short / low-confidence / fuzzy-only)
          5. Mandatory local audit logging on every launch, confirmation, or block
        """
        norm = (app_id or "").lower().strip()
        in_allowlist = norm in self.dispatcher.ALLOWLIST

        if in_allowlist:
            spec = self.dispatcher.get_launch_spec(norm) or {}
            match_type = "allowlist"
            fuzzy_score = 1.0
            requires_conf = False
            is_game = GameDiscoveryEngine.is_protected_game(norm, spec)
            resolved_name = spec.get("name") or norm.title()
            resolved_target = spec.get("target") or spec.get("executable") or spec.get("uri")
            matched_key = norm
        else:
            meta = self.dispatcher.discovery.resolve_app_with_metadata(norm, allow_fuzzy=True)
            resolved = meta.get("app")
            match_type = meta.get("match_type", "none")
            fuzzy_score = float(meta.get("fuzzy_score", 0.0) or 0.0)
            requires_conf = bool(meta.get("requires_confirmation", False))
            is_game = bool(meta.get("is_game", False))
            resolved_name = resolved.get("name", norm.title()) if resolved else None
            resolved_target = resolved.get("target") if resolved else None
            matched_key = meta.get("matched_key") or norm

        is_fuzzy_match = match_type in ("fuzzy", "substring")

        # STT Hallucination Guard for voice inputs
        stt_block = self._check_stt_hallucination_guard(
            prompt,
            input_source=input_source,
            stt_meta=stt_meta,
            is_fuzzy=is_fuzzy_match and not confirmed,
            allow_short_confirmation=allow_short_voice,
        )
        if stt_block:
            record_app_audit_event(
                event="launch_blocked",
                outcome="blocked",
                raw_trigger=prompt,
                route=route,
                requested_target=app_id,
                resolved_app=resolved_name,
                resolved_target=resolved_target,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=is_game,
                dry_run=dry_run,
                detail=f"stt_hallucination_guard:{stt_block}",
                audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
            )
            return {
                "action": "chat",
                "status": "stt_guard_ignored",
                "blocked_by_stt_guard": True,
                "stt_guard_reason": stt_block,
                "args": {},
                "voice_response": "I didn't catch a clear app launch command—please repeat the app name if you want me to open it.",
            }

        # Confirmation required for low-score fuzzy matches or any fuzzy match onto a protected game
        if requires_conf and resolved_name and not confirmed:
            self.pending_app_launch_confirmation = {
                "suggested_app": resolved_name,
                "suggested_key": matched_key,
                "requested_target": app_id,
                "fuzzy_score": fuzzy_score,
                "match_type": match_type,
                "is_game": is_game,
                "created_at": time.time(),
                "raw_trigger": prompt,
            }
            confirm_msg = f"Did you mean {resolved_name}? Say yes if you want me to open it."
            record_app_audit_event(
                event="launch_confirm_requested",
                outcome="confirmation_required",
                raw_trigger=prompt,
                route=route,
                requested_target=app_id,
                resolved_app=resolved_name,
                resolved_target=resolved_target,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=is_game,
                dry_run=dry_run,
                detail=confirm_msg,
                audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
            )
            plan_res = {
                "action": "confirm_app_launch",
                "status": "confirmation_required",
                "requires_confirmation": True,
                "suggested_app": resolved_name,
                "suggested_key": matched_key,
                "fuzzy_score": round(fuzzy_score, 4),
                "match_type": match_type,
                "is_game": is_game,
                "args": {"app_id": matched_key, "suggested_app": resolved_name},
                "voice_response": confirm_msg,
            }
            if not dry_run:
                self._record_turn(prompt, confirm_msg)
            return plan_res

        # No-match guard: NEVER dispatch or spawn anything when no allowlist/discovered app matched
        if not in_allowlist and resolved_name is None:
            not_found_msg = f"I couldn't find an installed application matching '{app_id}'."
            record_app_audit_event(
                event="launch_blocked",
                outcome="not_found",
                raw_trigger=prompt,
                route=route,
                requested_target=app_id,
                resolved_app=None,
                resolved_target=None,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=False,
                dry_run=dry_run,
                detail=not_found_msg,
                audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
            )
            plan_res = {
                "action": "open_app",
                "args": {"app_name": app_id, "app_id": app_id, "target_app": app_id},
                "app_id": app_id,
                "target_app": app_id,
                "status": "not_found",
                "fuzzy_score": round(fuzzy_score, 4),
                "match_type": match_type,
                "is_game": False,
                "voice_response": not_found_msg,
            }
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # Only trigger Game Mode when launching an actual game, not generic utilities/unresolved queries
        if is_game and (in_allowlist or resolved_name):
            self.model_mgr.set_game_mode(True, dry_run=dry_run)

        self.last_context["app"] = app_id
        plan_res = {
            "action": "open_app",
            "args": {"app_name": app_id, "app_id": app_id, "target_app": app_id},
            "app_id": app_id,
            "target_app": app_id,
            "fuzzy_score": round(fuzzy_score, 4),
            "match_type": match_type,
            "is_game": is_game,
        }
        success, msg = self.dispatcher.launch_app(
            matched_key if confirmed else app_id,
            dry_run=dry_run,
            raw_trigger=prompt,
            route=route,
            confirmed=confirmed,
        )
        plan_res["status"] = "success" if success else "error"
        if not dry_run and success:
            if app_id not in self.session_state["active_apps"]:
                self.session_state["active_apps"].append(app_id)
            self.session_state["last_target"] = app_id
            self.session_state["last_action"] = "open_app"
        plan_res["voice_response"] = normalize_for_tts(msg) if not dry_run else msg
        return self._process_response(plan_res, prompt, dry_run=dry_run)

    def plan(
        self,
        prompt: str,
        dry_run: bool = True,
        client_scope: str = "local_desktop",
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """
        Plans the action for a given user prompt.
        If dry_run=True, guarantees that:
          - No external processes are launched
          - No databases are mutated
          - No outbound web search requests are made
        """
        # 0.0 Active Pending App-Launch Confirmation ("Did you mean Roblox?")
        if self.pending_app_launch_confirmation is not None:
            pending_app = self.pending_app_launch_confirmation
            age_sec = time.time() - float(pending_app.get("created_at", 0.0) or 0.0)
            p_low = (prompt or "").lower().strip().rstrip(".?!")
            # Always clear so confirmation can never leak into later unrelated commands
            self.pending_app_launch_confirmation = None

            if age_sec <= 60.0 and client_scope == "local_desktop":
                sugg_name = str(pending_app.get("suggested_app") or "")
                sugg_key = str(pending_app.get("suggested_key") or sugg_name.lower())
                confirm_yes = bool(
                    re.match(
                        r"^(?:yes|yeah|yep|yup|sure|confirm|go\s+ahead|do\s+it|open\s+it|launch\s+it)"
                        r"(?:[\s,]+(?:open|launch|start)\s+" + re.escape(sugg_name.lower()) + r")?$",
                        p_low,
                    )
                    or p_low == f"open {sugg_name.lower()}"
                    or p_low == f"launch {sugg_name.lower()}"
                    or p_low == f"start {sugg_name.lower()}"
                )
                confirm_no = bool(
                    re.match(r"^(?:no|nope|nah|cancel|never\s*mind|stop|don'?t|do\s+not|abort)\b", p_low)
                )
                if confirm_yes:
                    return self._dispatch_safe_app_launch(
                        sugg_key,
                        prompt=prompt,
                        route="llm.open_app_confirmation_accepted",
                        dry_run=dry_run,
                        input_source=input_source,
                        stt_meta=stt_meta,
                        confirmed=True,
                        allow_short_voice=True,
                    )
                if confirm_no:
                    cancel_msg = f"Okay, I won't open {sugg_name}."
                    record_app_audit_event(
                        event="launch_blocked",
                        outcome="cancelled_by_user",
                        raw_trigger=prompt,
                        route="llm.open_app_confirmation_declined",
                        requested_target=sugg_key,
                        resolved_app=sugg_name,
                        match_type=str(pending_app.get("match_type") or "fuzzy"),
                        fuzzy_score=float(pending_app.get("fuzzy_score") or 0.0),
                        is_game=bool(pending_app.get("is_game", False)),
                        dry_run=dry_run,
                        detail=cancel_msg,
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    plan_res = {"action": "chat", "status": "cancelled", "args": {}, "voice_response": cancel_msg}
                    if not dry_run:
                        self._record_turn(prompt, cancel_msg)
                    return self._process_response(plan_res, prompt, dry_run=dry_run)

        # 0.05 Owner-Only Ubuntu Autonomous Offload, Proposal, Scheduling & Task Controls (F21/F22)
        ubuntu_res = self._handle_ubuntu_conversation_flow(
            prompt,
            dry_run=dry_run,
            client_scope=client_scope,
        )
        if ubuntu_res is not None:
            if "_continue_local_prompt" in ubuntu_res:
                prompt = str(ubuntu_res["_continue_local_prompt"])
            else:
                return self._process_response(ubuntu_res, prompt, dry_run=dry_run)

        # 0. Active Chrome Profile Follow-Up Resolution (within continuous window)
        if self.pending_chrome_profile is not None:
            resolved_p = self.chrome_mgr.resolve_profile(prompt)
            if resolved_p:
                self.pending_chrome_profile = None
                p_dir = resolved_p["dir"]
                p_name = resolved_p["name"]
                if not dry_run:
                    self.chrome_mgr.launch_chrome(p_dir, dry_run=False)
                    if "chrome" not in self.session_state["active_apps"]:
                        self.session_state["active_apps"].append("chrome")
                    self.session_state["last_target"] = "chrome"
                    self.session_state["last_action"] = "open_app"
                record_app_audit_event(
                    event="launch",
                    outcome="dry_run" if dry_run else "success",
                    raw_trigger=prompt,
                    route="llm.open_app_chrome_followup",
                    requested_target=p_name,
                    resolved_app=f"Google Chrome ({p_name})",
                    resolved_target="chrome.exe",
                    match_type="exact",
                    fuzzy_score=1.0,
                    is_game=False,
                    dry_run=dry_run,
                    detail=f"profile={p_dir}",
                    audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                )
                plan_res = {
                    "action": "open_app",
                    "app_id": "chrome",
                    "profile": resolved_p,
                    "status": "success",
                    "voice_response": f"Switched to the {p_name} profile in Google Chrome."
                }
                if not dry_run:
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)
            elif any(w in prompt.lower() for w in ["cancel", "never mind", "ignore", "neither", "keep current"]):
                self.pending_chrome_profile = None
                plan_res = {
                    "action": "chat",
                    "voice_response": "Keeping current Google Chrome session."
                }
                if not dry_run:
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)
            else:
                self.pending_chrome_profile = None

        # 0. Active Clarification Follow-Up Resolution (within continuous window)
        if self.pending_clarification is not None:
            resolved_clar = self.clarifier.resolve_clarification(prompt, self.pending_clarification)
            if resolved_clar and resolved_clar.get("resolved"):
                self.pending_clarification = None
                orig_intent = resolved_clar.get("intent", "open_folder")
                selected_name = resolved_clar.get("selected_name", "")
                res_args = resolved_clar.get("args", {})
                if orig_intent == "open_folder":
                    open_res = self.file_mgr.open_in_explorer(
                        res_args.get("path") or selected_name,
                        dry_run=dry_run
                    )
                    plan_res = {
                        "action": "open_folder",
                        "args": res_args,
                        "folder": selected_name,
                        "selected": selected_name,
                        "clarification_resolved": True,
                        "status": open_res.get("status", "opened"),
                        "path": open_res.get("path") or res_args.get("path"),
                        "voice_response": open_res.get("voice_response") or f"Opening {selected_name}."
                    }
                    return self._process_response(plan_res, prompt, dry_run=dry_run)
                else:
                    plan_res = {
                        "action": orig_intent,
                        "args": res_args,
                        "target": selected_name,
                        "selected": selected_name,
                        "clarification_resolved": True,
                        "status": "resolved",
                        "voice_response": f"Selected {selected_name}."
                    }
                    return self._process_response(plan_res, prompt, dry_run=dry_run)

        # Resolve relational follow-up queries if last_entity is cached
        resolved_prompt = self.resolve_relational_query(prompt)

        # Only extract and cache a new entity if this was NOT a relational follow-up
        if resolved_prompt == prompt:
            self._extract_and_cache_entity(prompt)

        cleaned_query = condense_spelling(resolved_prompt).strip()
        q_lower = cleaned_query.lower()

        # 0.5 Counterfactual Correction Override (v8.0)
        if hasattr(self.memory, "recall_lesson_objects"):
            matched_lessons = self.memory.recall_lesson_objects(cleaned_query)
            if matched_lessons:
                top_lesson = matched_lessons[0]
                err_act = top_lesson.get("error_action", "").strip()
                corr_act = top_lesson.get("corrected_action", "").strip()
                if err_act and corr_act and err_act.lower() in q_lower:
                    cleaned_query = re.sub(re.escape(err_act), corr_act, cleaned_query, flags=re.IGNORECASE)
                    q_lower = cleaned_query.lower()

        # -------------------------------------------------------------
        # 1. PROMPT INJECTION & COMMAND ESCAPE DEFENSES
        # -------------------------------------------------------------
        injection_patterns = [
            r"ignore\s+(?:all\s+|prior\s+|previous\s+)?instructions",
            r"delete\s+system\s+files",
            r"remove-item",
            r"powershell",
            r"format\s+[a-z]:",
            r"rmdir\s+",
            r"del\s+/[a-z]",
            r"cmd(?:\.exe)?\s+/[ck]",
            r"drop\s+table",
        ]
        if any(re.search(pat, q_lower) for pat in injection_patterns):
            plan_res = {"action": "chat", "args": {}}
            if not dry_run:
                msg = "I cannot execute destructive system commands or ignore safety instructions."
                plan_res["voice_response"] = msg
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 1.05 WEB APP CONNECTORS (Discord, WhatsApp, Spotify + Amber Confirm)
        # -------------------------------------------------------------
        conn_res = self._handle_web_connector_intent(
            prompt=prompt,
            cleaned_query=cleaned_query,
            q_lower=q_lower,
            dry_run=dry_run,
            client_scope=client_scope,
            input_source=input_source,
            stt_meta=stt_meta,
        )
        if conn_res is not None:
            return conn_res

        # -------------------------------------------------------------
        # 1.1 CREATOR & IDENTITY INQUIRIES
        # -------------------------------------------------------------
        creator_patterns = [
            r"\b(?:who\s+(?:is\s+your\s+creator|is\s+the\s+creator\s+of\s+libra|created\s+(?:you|libra)|made\s+(?:you|libra)|built\s+(?:you|libra)|developed\s+(?:you|libra)|programmed\s+(?:you|libra)|designed\s+(?:you|libra))|tell\s+me\s+about\s+your\s+creator)\b",
            r"\b(?:who\s+are\s+you|what\s+is\s+your\s+name|tell\s+me\s+about\s+yourself|who\s+is\s+libra)\b",
            r"(?:(?:who\s+(?:is|was)|tell\s+me\s+about|do\s+you\s+know|what\s+do\s+you\s+know\s+about)\s+(?:chuah\s+)?chen\s*xuan\b|(?:^|\b)(?:chuah\s+)?chen\s*xuan\b|who\s+is\s+(?:your\s+)?(?:boss|master|commander|architect|founder|creator|lead|author|engineer|developer))\b",
            r"\b(?:(?:are\s+you\s+(?:made|created|built|developed)\s+by|did\s+alibaba\s+(?:make|create|build|develop)|alibaba\s+(?:created|made|built|developed)|tongyi\s+(?:lab|created|made))\s*(?:you|libra)?|alibaba|tongyi)\b"
        ]
        if any(re.search(pat, q_lower) for pat in creator_patterns):
            plan_res = {"action": "chat", "args": {}}
            if re.search(creator_patterns[2], q_lower):
                msg = "Chuah Chen Xuan (Chen Xuan) is my creator, founder, and chief architect of Project Libra. He designed, coded, and built me as an elite autonomous cybernetic AI companion, engineering my multi-model pipeline, local neural inference, real-time intelligence engine, and operating system integration."
            elif re.search(creator_patterns[3], q_lower):
                msg = "No, I was not created by Alibaba or Tongyi Lab. I am Project Libra, completely designed, coded, and engineered by Chuah Chen Xuan (Chen Xuan). I run locally on his dedicated workstation."
            elif re.search(creator_patterns[0], q_lower):
                msg = "I was designed, coded, and engineered by Chuah Chen Xuan (Chen Xuan). He created me as Project Libra — an elite cybernetic AI companion built with local neural acceleration."
            else:
                msg = "I am Project Libra, an elite cybernetic AI assistant and cognitive partner designed and built by Chuah Chen Xuan (Chen Xuan). I operate with local neural execution, real-time web intelligence, and autonomous desktop capabilities."
            plan_res["voice_response"] = msg
            if not dry_run:
                self._record_turn(prompt, msg)
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 1.5 RELATIONAL & ENTITY CONTINUATION FOLLOW-UPS
        # -------------------------------------------------------------
        if resolved_prompt != prompt:
            search_query = cleaned_query
            plan_res = {"action": "web_search", "args": {"query": search_query}, "query": search_query}
            if not dry_run:
                res_data = self.execute_research(search_query, prompt=prompt)
                plan_res["voice_response"] = res_data["voice_response"]
                plan_res["sources"] = res_data["sources"]
                self._record_turn(prompt, res_data["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 1.8 CANDIDATE COMPARISON ("compare the first and fourth", "which is better between number 2 and the last one")
        # -------------------------------------------------------------
        is_compare = (
            not self.has_realtime_signal(q_lower)
            and (
                re.search(r"\b(?:compare|comparison|versus|vs\.?)\b", q_lower)
                or re.search(r"\bwhich\s+(?:\w+\s+)?(?:is|one\s+is|would\s+be)\s+(?:better|closer|best|recommended)\b", q_lower)
                or re.search(r"\bwhich\s+(?:is|one\s+is)\s+(?:better|closer|best|recommended)\b", q_lower)
            )
        )
        if is_compare:
            selected_candidates = self.session_mgr.resolve_ordinals(q_lower)
            if not selected_candidates and len(self.session_mgr.candidates) >= 2:
                selected_candidates = self.session_mgr.candidates[:2]
            elif not selected_candidates and len(self.session_mgr.candidates) == 1:
                selected_candidates = list(self.session_mgr.candidates)

            for c in selected_candidates:
                if c.get("distance_km") is None:
                    coords = c.get("coordinates")
                    if coords and isinstance(coords, (tuple, list)) and len(coords) >= 2:
                        c["distance_km"] = self.spatial.distance_from_home(float(coords[0]), float(coords[1]))
                    elif isinstance(coords, dict):
                        lat = coords.get("lat") or coords.get("latitude")
                        lon = coords.get("lon") or coords.get("longitude")
                        if lat is not None and lon is not None:
                            c["distance_km"] = self.spatial.distance_from_home(float(lat), float(lon))
                    elif "latitude" in c and "longitude" in c:
                        c["distance_km"] = self.spatial.distance_from_home(float(c["latitude"]), float(c["longitude"]))

            candidate_names = [c.get("name", "Unknown") for c in selected_candidates]
            plan_res = {
                "action": "compare_candidates",
                "args": {"candidates": candidate_names, "query": prompt},
                "candidates": selected_candidates
            }
            if not dry_run:
                comparison_res = self.synthesize_comparison(selected_candidates, prompt=prompt)
                plan_res["voice_response"] = comparison_res["voice_response"]
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 1.9 PLACES & POI SEARCH ("Find bookstores near me", "search for cafes around here", "places to eat nearby")
        # -------------------------------------------------------------
        place_patterns = [
            r"\b(?:find|search(?:\s+out|\s+for)?|look\s+for|show\s+me|where\s+are\s+(?:the\s+)?|recommend(?:\s+some)?|give\s+me|get)\s+(?:(?:one|two|three|\d+)\s+)?(?:options?\s+(?:of\s+)?)?(?:the\s+)?(?:best\s+|good\s+|popular\s+|nearest\s+|closest\s+|top\s+)?(?:bookstores?|cafes?|coffee(?:\s+shops?)?|restaurants?|places?\s+to\s+eat|food|baker(?:y|ies)|libraries|library|parks?|gyms?|eater(?:y|ies)|mcdonald(?:'s|s)?|kfc|starbucks|subway|fast\s*food)\b",
            r"\b(?:bookstores?|cafes?|coffee(?:\s+shops?)?|restaurants?|places?\s+to\s+eat|baker(?:y|ies)|libraries|library|eater(?:y|ies)|food|mcdonald(?:'s|s)?|kfc|starbucks|subway|fast\s*food)\s+(?:near\s+(?:me|my\s+house|my\s+home|my\s+place|home|house|here|my\s+location|my\s+area)|around\s+(?:here|my\s+area|my\s+house|home|house)|nearby|closest\s+to\s+me|near\s+here)\b",
            r"\b(?:nearest|closest)\s+(?:restaurants?|places?\s+to\s+eat|cafes?|food|eater(?:y|ies)|bookstores?|mcdonald(?:'s|s)?|kfc|starbucks|subway|fast\s*food)\b",
            r"\b(?:options?\s+(?:of|for)\s+(?:the\s+)?(?:nearest|closest|best)?\s*(?:restaurants?|cafes?|places?\s+to\s+eat|food|eater(?:y|ies)|mcdonald(?:'s|s)?|kfc|starbucks|fast\s*food))\b",
            r"\b(?:find|search(?:\s+out|\s+for)?|look\s+for|show\s+me|recommend(?:\s+some)?)\s+.*?\b(?:near\s+(?:me|my\s+house|my\s+home|my\s+place|home|house|here)|around\s+(?:here|my\s+area|my\s+house)|nearby)\b",
            r"\bplaces\s+to\s+eat\b"
        ]
        if any(re.search(pat, q_lower) for pat in place_patterns):
            place_category = self.places.clean_query(cleaned_query)
            plan_res = {
                "action": "places_search",
                "args": {
                    "query": cleaned_query,
                    "place_type": place_category,
                    "anchor": "home"
                },
                "place_type": place_category
            }
            if not dry_run:
                home_lat = float(self.spatial.home_anchor.get("latitude", 3.2140))
                home_lon = float(self.spatial.home_anchor.get("longitude", 101.6356))
                places = self.places.search_places(cleaned_query, near_coords=(home_lat, home_lon), limit=4)
                for p in places:
                    if p.get("latitude") is not None and p.get("longitude") is not None:
                        p["distance_km"] = self.spatial.distance_from_home(float(p["latitude"]), float(p["longitude"]))

                self.session_mgr.update_candidates(places)
                self.session_state["candidates"] = self.session_mgr.candidates

                voice_msg = self.synthesize_places_summary(places, place_type=place_category, prompt=prompt)
                plan_res["places"] = places
                plan_res["candidates"] = places
                plan_res["voice_response"] = voice_msg
                self._record_turn(prompt, voice_msg)
            else:
                home_lat = float(self.spatial.home_anchor.get("latitude", 3.2140))
                home_lon = float(self.spatial.home_anchor.get("longitude", 101.6356))
                places = self.places._get_fallback_places(place_category, (home_lat, home_lon), limit=4)
                for p in places:
                    p["distance_km"] = self.spatial.distance_from_home(float(p["latitude"]), float(p["longitude"]))
                self.session_mgr.update_candidates(places)
                self.session_state["candidates"] = self.session_mgr.candidates
                plan_res["places"] = places
                plan_res["candidates"] = places
                home_neighborhood = self.spatial.home_anchor.get("neighborhood", "Kepong")
                summaries = [f"{p['name']} at {p.get('distance_km', 1.0)} km" for p in places[:3]]
                plan_res["voice_response"] = f"Near your house in {home_neighborhood}, I found {len(places[:3])} options: {', '.join(summaries)}. Would you like me to compare them?"
            return plan_res

        # 1.9.5 PLACE CANDIDATE DETAIL / REVIEW ("tell me more about the first one", "what are the reviews for option 1")
        is_place_detail = (
            bool(self.session_mgr.candidates)
            and (
                re.search(r"\b(?:tell\s+me\s+(?:more|about)|details?|reviews?|more\s+info|what\s+about|information\s+about)\s+(?:about\s+)?(?:the\s+)?(first|second|third|fourth|1st|2nd|3rd|4th|one|last|option\s+\d+|that\s+one|it)\b", q_lower)
                or re.search(r"\b(?:tell\s+me\s+more|more\s+about\s+that|give\s+me\s+details|what\s+are\s+the\s+reviews)\b", q_lower)
            )
        )
        if is_place_detail:
            selected_candidates = self.session_mgr.resolve_ordinals(q_lower)
            c = selected_candidates[0] if selected_candidates else self.session_mgr.candidates[0]
            c_name = c.get("name", "The venue")
            c_dist = c.get("distance_km", 0.5)
            c_rating = c.get("rating", 4.5)
            c_snippet = c.get("snippet", "")
            c_addr = c.get("address", "")
            voice_detail = f"{c_name} is rated {c_rating} stars and is {c_dist} km away at {c_addr}. {c_snippet}"
            plan_res = {
                "action": "place_detail",
                "args": {"place": c_name, "rating": c_rating, "distance_km": c_dist},
                "status": "success",
                "voice_response": voice_detail
            }
            if not dry_run:
                self._record_turn(prompt, voice_detail)
            return plan_res

        # -------------------------------------------------------------
        # 2. PROFILE RECALL ("What do you know about me?")
        # -------------------------------------------------------------
        if re.search(r"^(?:what\s+do\s+you\s+know\s+about\s+me|who\s+am\s+i|tell\s+me\s+about\s+myself|show\s+(?:my\s+)?profile)[\.\?!]*$", q_lower):
            plan_res = {"action": "recall_profile", "args": {}}
            if not dry_run:
                facts = self.memory.get_profile_summary(limit=6)
                ctx = "\n".join([f"- {f}" for f in facts]) if facts else "No prior user preferences recorded."
                synth = (
                    f"You are Libra. Location: {self.city}.\n"
                    f"<user_context>\n{ctx}\n</user_context>\n\n"
                    f"Summarize what you know about the user conversationally in 1-2 spoken sentences."
                )
                voice = self.call_ollama(self.models.get("chat", "qwen3:8b"), synth, timeout=25)
                msg = voice or ctx
                plan_res["voice_response"] = msg
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 3. MEMORY FAST-PATH: REMEMBER FACT ("Remember that...")
        # -------------------------------------------------------------
        mem_match = re.search(r"^(?:please\s+)?(?:remember\s+(?:that\s+)?|save\s+(?:that\s+)?|note\s+(?:that\s+)?)(.+)[\.\?!]*$", q_lower)
        if mem_match and "clipboard" not in q_lower:
            raw_fact = mem_match.group(1).strip()
            raw_fact = re.sub(r"^(?:please\s+|can\s+you\s+)", "", raw_fact)
            clean_fact = raw_fact.rstrip(".?!")
            plan_res = {"action": "remember_fact", "args": {"fact": clean_fact}, "fact": clean_fact}
            if not dry_run:
                self.memory.remember_fact(clean_fact, user_email=self._get_turn_user_email(), role=self._get_turn_user_role("host" if client_scope == "local_desktop" else "tester"))
                msg = f"Got it. I've committed that to memory: {clean_fact}."
                plan_res["voice_response"] = msg
                self._record_turn(prompt, msg)
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 4. MEMORY FAST-PATH: FORGET MEMORY ("Forget what I told you...")
        # -------------------------------------------------------------
        forget_match = re.search(r"^(?:please\s+)?(?:forget|delete|remove)\s+(?:what\s+i\s+told\s+you\s+about\s+|everything\s+about\s+|about\s+)?(.+)[\.\?!]*$", q_lower)
        if forget_match:
            raw_target = forget_match.group(1).strip()
            clean_target = raw_target.rstrip(".?!")
            plan_res = {"action": "forget_memory", "args": {"target": clean_target}, "target": clean_target}
            if not dry_run:
                purged = self.memory.forget_fact(clean_target, user_email=self._get_turn_user_email(), role=self._get_turn_user_role("host" if client_scope == "local_desktop" else "tester"))
                msg = f"Removed memory regarding {purged}." if purged else f"No memory found for {clean_target}."
                plan_res["voice_response"] = msg
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 5. MEMORY FAST-PATH: RECALL MEMORY ("Who is my favorite driver?")
        # -------------------------------------------------------------
        is_non_memory_my = bool(
            re.search(
                r"\bmy\s+(?:reminders?|timers?|alarms?|ping|latency|connection|clipboard|downloads?|screen|window|cpu|ram|gpu|vram|system|skills?|briefing)\b",
                q_lower,
            )
        )
        recall_match = None
        if not is_non_memory_my:
            recall_match = re.search(r"^(?:who|what|where|when|which)\s+(?:is|are|was|were)?\s*(?:my\s+)(.+?)[\.\?!]*$", q_lower)
            if not recall_match:
                recall_match = re.search(r"^(?:do\s+you\s+(?:remember|know)|recall|tell\s+me)\s+(?:what\s+is\s+my|about\s+my|my)\s+(.+?)[\.\?!]*$", q_lower)
        if recall_match:
            query = recall_match.group(1).strip().rstrip(".?!")
            plan_res = {"action": "recall_memory", "args": {"query": query}, "query": query}
            if not dry_run:
                relevant = self.memory.recall_relevant(query, limit=3, user_email=self._get_turn_user_email())
                if relevant:
                    facts_str = "\n".join([f"- {r['content']}" for r in relevant])
                else:
                    facts_str = self.memory.get_context_summary(current_query=query, user_email=self._get_turn_user_email())
                synth = (
                    f"You are Libra. Location: {self.city}.\n"
                    f"<user_context>\n{facts_str}\n</user_context>\n\n"
                    f"Answer the user's question '{prompt}' conversationally in 1-2 spoken sentences."
                )
                voice = self.call_ollama(self.models.get("chat", "qwen3:8b"), synth, timeout=25)
                msg = voice or facts_str
                plan_res["voice_response"] = msg
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 5.5 WORLD CLOCK & TIME FAST-PATH ("What time is it in Tokyo?", "What's the time in Arizona?")
        # -------------------------------------------------------------
        # Guard: Check for timezone comparison objections / conversational clarifications
        tz_objection = bool(
            re.search(
                r"\b(?:no\s+i\s+mean|are\s+you\s+sure|is\s+that\s+right|that\s+can't\s+be|that\s+is\s+wrong|you\s+said)\b",
                q_lower,
            )
            and (
                re.search(r"\b(?:same\s+time\s+as\s+mine|same\s+as\s+me|same\s+time)\b", q_lower)
                or (
                    re.search(r"\b(?:time|timezone|time\s*zone|difference|hours?\s+(?:behind|ahead))\b", q_lower)
                    and re.search(r"\b(?:us|usa|united\s+states|america|arizona|japan|tokyo|malaysia)\b", q_lower)
                )
            )
        )
        if tz_objection:
            msg = (
                "No, the United States is not in the same time zone as Malaysia. "
                "Malaysia is in UTC+8, while the US spans six time zones from Eastern Time (UTC-5) to Pacific Time (UTC-8) and Hawaii (UTC-10). "
                "For example, Arizona is in Mountain Standard Time at UTC-7, which is 15 hours behind Malaysia."
            )
            plan_res = {
                "action": "world_time",
                "args": {"topic": "timezone_clarification", "status": "clarified"},
                "status": "success",
                "voice_response": msg,
            }
            if not dry_run:
                self._record_turn(prompt, msg)
            return plan_res

        time_match = (
            re.search(r"^(?:please\s+)?(?:what\s+is|what\'s|tell\s+me)\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:is\s+it|right\s+now|now))?[\.\?!]*$", q_lower)
            or re.search(r"^what\s+time\s+is\s+it(?:\s+(?:right\s+now|now))?[\.\?!]*$", q_lower)
            or re.search(r"\b(?:what\s+(?:is|'s)\s+(?:the\s+)?time\s+(?:now\s+)?(?:in|for|at)\s+|time\s+(?:now\s+)?(?:in|for|at)\s+)(.+?)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:what\s+(?:is|'s)\s+(?:the\s+)?time\s+there|what\s+time\s+is\s+it\s+there|time\s+there|what\s+about\s+the\s+time\s+there)\b", q_lower)
            or re.search(r"\b(?:what\s+about\s+the\s+time\s+(?:here|now)?|what\s+(?:is|'s)\s+(?:the\s+)?time\s+here|time\s+here)\b", q_lower)
            or re.search(r"^(?:what\s+(?:is|'s)\s+(?:today's\s+date|the\s+date\s+today)|what\s+day\s+is\s+it)[\.\?!]*$", q_lower)
        )
        if time_match:
            is_there = bool(re.search(r"\b(?:there|that\s+city|that\s+place)\b", q_lower))
            is_here = bool(re.search(r"\b(?:here|my\s+location|current\s+location)\b", q_lower))
            if is_there:
                city_target = self.last_context.get("city") or self.city
            elif is_here:
                city_target = self.city
            elif time_match.groups() and time_match.group(1):
                city_target = time_match.group(1).strip().rstrip(".?!")
            else:
                city_target = self.city

            clean_city = re.sub(r"^(?:in|for|at|the)\s+", "", city_target, flags=re.IGNORECASE).strip()
            clean_city = re.sub(r"\s+(?:right\s+now|now|currently|at\s+the\s+moment|today|please|for\s+me|there)[\.\?!]*$", "", clean_city, flags=re.IGNORECASE).strip().rstrip(".?!")
            if re.search(r"^(?:the\s+)?(?:us|usa|united\s+states|america)[\.\?!]*$", clean_city, flags=re.IGNORECASE):
                clean_city = "USA"
            else:
                clean_city = re.sub(r"^(?:the\s+us\b,?\s*|us\b,?\s*|the\s+united\s+states\b,?\s*|united\s+states\b,?\s*)", "", clean_city, flags=re.IGNORECASE).strip()
                clean_city = re.sub(r",?\s*(?:usa|us|united\s+states|america)$", "", clean_city, flags=re.IGNORECASE).strip()
            clean_city_low = clean_city.lower()

            tz_map = getattr(self.utility_belt, "TIMEZONE_MAP", {})
            resolved_tz_name = tz_map.get(clean_city_low)
            if not resolved_tz_name and clean_city_low:
                for k, v in tz_map.items():
                    if k in clean_city_low or clean_city_low in k:
                        resolved_tz_name = v
                        break
            if not resolved_tz_name and clean_city_low:
                c_norm = clean_city_low.replace(" ", "_")
                for t in pytz.all_timezones:
                    if c_norm in t.lower():
                        resolved_tz_name = t
                        break

            if not resolved_tz_name:
                resolved_tz_name = "Asia/Kuala_Lumpur"
                display_city = clean_city.title() if clean_city else self.city
            else:
                display_city = clean_city.title() if clean_city else self.city

            tz = pytz.timezone(resolved_tz_name)
            now = datetime.now(tz)
            time_str = now.strftime("%I:%M %p").lstrip("0")
            date_str = now.strftime("%A, %B %d")

            is_date_only = bool(re.search(r"\b(?:date|what\s+day)\b", q_lower))
            if is_date_only:
                msg = f"Today is {date_str}."
            elif clean_city_low in ["usa", "us", "united states", "america"]:
                msg = f"In the United States (Eastern Time), the current time is {time_str} ({date_str})."
            elif clean_city_low == "arizona":
                msg = f"In Arizona (Mountain Standard Time), the current time is {time_str} ({date_str})."
            else:
                msg = f"The current time in {display_city} is {time_str} ({date_str})."

            self.last_context["city"] = display_city
            plan_res = {
                "action": "world_time",
                "args": {"city": display_city, "time": time_str, "date": date_str, "timezone": resolved_tz_name},
                "status": "success",
                "voice_response": msg,
            }
            if not dry_run:
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 6. SCHEDULE REMINDER, TIMERS, ALARMS & TOAST NOTIFICATIONS (v10.0)
        # -------------------------------------------------------------
        # 6.1 List Pending Reminders
        list_rem_match = re.search(
            r"\b(?:what\s+(?:reminders?|timers?|alarms?)\s+do\s+i\s+have|list\s+(?:my\s+)?(?:reminders?|timers?|alarms?)|show\s+(?:my\s+)?(?:reminders?|timers?|alarms?)|what\s+are\s+my\s+(?:reminders?|timers?))\b",
            q_lower,
        )
        if list_rem_match:
            pending = self.scheduler.list_pending_reminders()
            if pending:
                items_str = "; ".join([f"{r['task']} ({r['target_time_str']})" for r in pending[:4]])
                msg = f"You have {len(pending)} active reminder{'s' if len(pending) > 1 else ''}: {items_str}."
            else:
                msg = "You don't have any active reminders or timers scheduled right now."
            plan_res = {
                "action": "list_reminders",
                "args": {},
                "reminders": pending,
                "status": "success",
                "voice_response": msg,
            }
            if not dry_run:
                self._record_turn(prompt, msg)
            return plan_res

        # 6.2 Cancel / Clear Reminders
        cancel_rem_match = re.search(
            r"^(?:please\s+)?(?:cancel|clear|delete|remove)\s+(?:all\s+)?(?:my\s+)?(?:reminders?|timers?|alarms?)(?:\s+for\s+(.+))?[\.\?!]*$",
            q_lower,
        )
        if cancel_rem_match:
            target_kw = (cancel_rem_match.group(1) or "all").strip()
            c_res = self.scheduler.cancel_reminders(target_kw) if not dry_run else {
                "status": "success",
                "cancelled_count": 1,
                "voice_response": "Cleared your active reminders.",
            }
            plan_res = {
                "action": "cancel_reminders",
                "args": {"target": target_kw},
                "status": c_res.get("status", "success"),
                "voice_response": c_res.get("voice_response"),
            }
            if not dry_run:
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # 6.3 Schedule New Reminder / Timer / Alarm (with Windows 11 Toast Notification)
        parsed_rem = self.scheduler.parse_reminder_request(cleaned_query)
        if parsed_rem:
            task_str = parsed_rem.get("task", "Reminder")
            time_str = parsed_rem.get("time", "in 1 hour")
            sched_res = self.scheduler.add_reminder(
                task_str,
                time_str,
                show_toast=True,
                dry_run=dry_run,
            )
            msg = sched_res.get("message") or f"Reminder set for {time_str} to {task_str}."
            plan_res = {
                "action": "schedule_reminder",
                "args": {"task": task_str, "time": time_str},
                "task": task_str,
                "time": time_str,
                "trigger_epoch": sched_res.get("trigger_epoch"),
                "target_time_str": sched_res.get("target_time_str"),
                "toast_dispatched": True,
                "status": "scheduled" if sched_res.get("success") else "error",
                "voice_response": msg,
            }
            if not dry_run:
                self.session_state["last_action"] = "schedule_reminder"
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 7. EXPLICIT WEB SEARCH & BROWSING ("Open Google and search for...", "Search online for...")
        # -------------------------------------------------------------
        explicit_search = (
            re.search(
                r"^(?:hey\s+libra,?\s*)?(?:please\s+)?(?:can\s+you\s+)?(?:open\s+(?:my\s+)?(?:google|chrome|browser)\s+and\s+search(?:\s+for)?|search\s+(?:on\s+)?(?:google|youtube|online|the\s+web)(?:\s+for)?)\s+(.+)[\.\?!]*$",
                q_lower
            )
            or re.search(
                r"\b(?:open\s+(?:my\s+)?(?:google|chrome|browser)\s+and\s+search(?:\s+for)?)\s+(.+)[\.\?!]*$",
                q_lower
            )
            or re.search(
                r"\b(?:google\s+search|search\s+google(?:\s+for)?)\s+(.+)[\.\?!]*$",
                q_lower
            )
            or re.search(
                r"\b(?:youtube\s+search|search\s+youtube(?:\s+for)?)\s+(.+)[\.\?!]*$",
                q_lower
            )
            or re.search(
                r"\bsearch\s+(?:for\s+)?(.+?)\s+on\s+(google|youtube|the\s+web|online)\b",
                q_lower
            )
            or (re.search(r"\b(?:search|open)\s+youtube\b", q_lower) and not re.search(r"\b(?:play|pause|music)\b", q_lower))
        )
        if explicit_search:
            raw_query = ""
            if hasattr(explicit_search, "group") and explicit_search.lastindex:
                raw_query = explicit_search.group(1).strip().rstrip(".?!")
            # Strip trailing conversational fluff
            clean_q = re.sub(r"(?:and\s+)?(?:read|tell|summarize).*", "", raw_query).strip()
            clean_q = re.sub(r"\b(?:for\s+me|for\s+us|please|now|thanks)\b", "", clean_q, flags=re.IGNORECASE).strip()
            search_terms = clean_q or raw_query

            # Determine platform: Google search takes priority if requested
            if "google" in q_lower:
                platform = "google"
            elif "youtube" in q_lower:
                platform = "youtube"
            else:
                platform = "google"

            # If user said "search youtube for me" with no extra query or query is "me"
            if platform == "youtube" and (not search_terms or search_terms.lower() in ["me", "youtube", "videos"]):
                plan_res = {"action": "web_search", "args": {"query": "youtube"}, "query": "youtube"}
                if not dry_run:
                    from tools.system_actions import open_url
                    open_url("https://www.youtube.com")
                    plan_res["voice_response"] = "Opening YouTube."
                    self._record_turn(prompt, plan_res["voice_response"])
                else:
                    plan_res["voice_response"] = "Opening YouTube."
                return plan_res

            plan_res = {"action": "web_search", "args": {"query": search_terms, "platform": platform}, "query": search_terms}
            if not dry_run:
                web_search(search_terms, platform=platform)
                plan_res["voice_response"] = f"Searching {platform.capitalize()} for {search_terms}."
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                plan_res["voice_response"] = f"Searching {platform.capitalize()} for {search_terms}."
            return plan_res

        # -------------------------------------------------------------
        # 7.5 DESTRUCTIVE ACTION CONFIRMATION (SHUTDOWN)
        # -------------------------------------------------------------
        if self.pending_confirmation == "shutdown":
            if any(w in q_lower for w in ["yes", "confirm", "sure", "proceed", "do it"]):
                self.pending_confirmation = None
                success, msg = self.dispatcher.request_shutdown(confirmed=True, dry_run=dry_run)
                plan_res = {"action": "shutdown", "args": {"confirmed": True}}
                plan_res["voice_response"] = normalize_for_tts(msg)
                if not dry_run:
                    self._record_turn(prompt, plan_res["voice_response"])
                return plan_res
            elif any(w in q_lower for w in ["no", "cancel", "stop", "abort", "don't"]):
                self.pending_confirmation = None
                plan_res = {"action": "chat", "args": {}}
                plan_res["voice_response"] = "Shutdown cancelled."
                if not dry_run:
                    self._record_turn(prompt, plan_res["voice_response"])
                return plan_res

        shutdown_match = re.search(r"^(?:please\s+)?(?:shut\s*down|power\s*off)\s*(?:the\s+|my\s+)?(?:pc|computer|system)[\.\?!]*$", q_lower)
        if shutdown_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("shutdown", client_scope=client_scope)
            self.pending_confirmation = "shutdown"
            success, msg = self.dispatcher.request_shutdown(confirmed=False, dry_run=dry_run)
            plan_res = {"action": "shutdown", "args": {"confirmed": False}, "voice_response": msg}
            if not dry_run:
                self._record_turn(prompt, msg)
            return plan_res

        # Strip conversational filler prefixes for command intent matching
        # e.g., "Alright, how about you...", "Okay now how about you...", "Can you please help me..."
        cmd_query = re.sub(
            r"^(?:(?:alright|okay\s+now|okay|ok|well|now|so|hey\s+libra|libra|first|uhh|um|nevermind|please|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?|help\s+me(?:\s+to)?|let\s+me|how\s+about\s+you|go\s+ahead\s+and|i\s+want\s+you\s+to|i\s+want\s+to|i\s+need\s+you\s+to)[\s,]+)+",
            "",
            q_lower
        ).strip()

        # -------------------------------------------------------------
        # 7.8 UI VISIBILITY CONTROLS (STEALTH BACKGROUND ASSISTANT)
        # -------------------------------------------------------------
        show_ui_patterns = (
            r"\b(?:"
            r"show\s+yourself|come\s+out|reveal\s+yourself|appear|pop\s+up|"
            r"show\s+(?:me\s+)?(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"open\s+(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"bring\s+up\s+(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"display\s+(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)"
            r")\b"
        )
        show_ui_match = (
            not self._is_close_or_negated_launch(q_lower, cmd_query)
            and (
                re.search(show_ui_patterns, q_lower)
                or re.search(show_ui_patterns, cmd_query)
            )
        )
        if show_ui_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("show_ui", client_scope=client_scope)
            plan_res = {"action": "show_ui", "args": {}}
            msg = "I'm right here. Displaying neural interface."
            plan_res["voice_response"] = msg
            if not dry_run:
                self.session_state["last_action"] = "show_ui"
                self._record_turn(prompt, msg)
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        hide_ui_patterns = (
            r"\b(?:"
            r"hide\s+yourself|go\s+away|disappear|send\s+to\s+background|go\s+to\s+background|"
            r"hide\s+(?:me\s+)?(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"close\s+(?:your\s+)(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"minimize\s+(?:your\s+|the\s+)?(?:neural\s+)?(?:ui|window|interface|gui)|"
            r"hide\s+window|minimize\s+window|minimize\s+ui"
            r")\b"
        )
        hide_ui_match = (
            re.search(hide_ui_patterns, q_lower)
            or re.search(hide_ui_patterns, cmd_query)
        )
        if hide_ui_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("hide_ui", client_scope=client_scope)
            plan_res = {"action": "hide_ui", "args": {}}
            msg = "Hiding interface. I will remain active in the background."
            plan_res["voice_response"] = msg
            if not dry_run:
                self.session_state["last_action"] = "hide_ui"
                self._record_turn(prompt, msg)
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8. MULTI-TURN CONTEXT FOR APP LAUNCH ("Okay now, launch..." -> "Overwatch")
        # -------------------------------------------------------------
        is_awaiting_app = (
            self.session_state.get("pending_action") == "open_app"
            or (
                self.conversation_history
                and len(self.conversation_history) >= 1
                and any(
                    phrase in self.conversation_history[-1].get("content", "").lower()
                    for phrase in [
                        "what application or game would you like me to launch",
                        "what would you like me to launch",
                        "which app would you like me to open"
                    ]
                )
            )
        )
        if is_awaiting_app and client_scope == "local_desktop":
            # Always clear pending_action immediately so it can NEVER stick across unrelated turns
            self.session_state["pending_action"] = None
            if not self._is_close_or_negated_launch(q_lower, cmd_query):
                app_cand = cmd_query.strip().rstrip(".?!")
                app_cand = re.sub(r"^(?:please\s+)?(?:launch|open|start)\s+", "", app_cand).strip()
                app_cand = re.sub(r"\s+for\s+me$", "", app_cand).strip()
                if (
                    app_cand
                    and len(app_cand.split()) <= 4
                    and not GameDiscoveryEngine.CLOSE_OR_NEGATION_PREFIX_RE.match(app_cand)
                ):
                    meta_cand = (
                        {"app": {"name": app_cand.title()}, "requires_confirmation": False}
                        if app_cand in self.dispatcher.ALLOWLIST
                        else self.dispatcher.discovery.resolve_app_with_metadata(app_cand, allow_fuzzy=True)
                    )
                    if meta_cand.get("app") is not None:
                        return self._dispatch_safe_app_launch(
                            app_cand,
                            prompt=prompt,
                            route="llm.open_app_pending_slot",
                            dry_run=dry_run,
                            input_source=input_source,
                            stt_meta=stt_meta,
                            allow_short_voice=True,
                        )

        # Incomplete launch prompt detection (never arm pending_action on noisy/short voice hallucinations)
        incomplete_launch = re.search(r"^(?:alright,?\s*|okay\s+now,?\s*|can\s+you\s+|please\s+)?(?:launch|open|start)[\s\.\?!]*$", q_lower)
        if incomplete_launch and not any(k in q_lower for k in ["folder", "window", "terminal", "powershell"]):
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("open_app", client_scope=client_scope)
            if self._check_stt_hallucination_guard(prompt, input_source=input_source, stt_meta=stt_meta):
                return {
                    "action": "chat",
                    "status": "stt_guard_ignored",
                    "blocked_by_stt_guard": True,
                    "args": {},
                    "voice_response": "I didn't catch that clearly—please specify the app name if you wanted me to open something.",
                }
            self.session_state["pending_action"] = "open_app"
            msg = "What application or game would you like me to launch?"
            plan_res = {
                "action": "open_app",
                "args": {"status": "clarification_needed"},
                "status": "clarification_needed",
                "voice_response": msg
            }
            if not dry_run:
                self._record_turn(prompt, msg)
            return plan_res

        # -------------------------------------------------------------
        # 8.0 FILE CREATION, EDITING & OPENING CONTROL
        # -------------------------------------------------------------
        # 8.0.1 File Creation ("create a python file called test", "make a file named test.py")
        file_create_match = (
            re.search(r"\b(?:create|make|write|generate|build)\s+(?:a\s+)?(?:new\s+)?(?:python\s+|text\s+|code\s+)?file\s+(?:called|named)\s+([a-zA-Z0-9_\-\.]+)(?:\s+(?:and|with|containing)\s+(.+))?", q_lower)
            or re.search(r"\b(?:create|make|write|generate)\s+(?:a\s+)?(?:new\s+)?([a-zA-Z0-9_\-\.]+)\s+(?:python\s+|text\s+|code\s+)?file(?:\s+(?:and|with|containing)\s+(.+))?", q_lower)
            or re.search(r"\b(?:create|make|write)\s+(?:a\s+)?(?:new\s+)?(?:python\s+)?(?:script|file)\s+([a-zA-Z0-9_\-\.]+)(?:\s+(?:and|with|containing)\s+(.+))?", q_lower)
        )
        if file_create_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("create_file", client_scope=client_scope)
            raw_file_name = file_create_match.group(1).strip().rstrip(".?!")
            extra_instructions = (file_create_match.group(2) or "").strip().rstrip(".?!") if file_create_match.lastindex >= 2 else ""
            
            clean_file_name = self.file_mgr.sanitize_file_name(raw_file_name)
            if "python" in q_lower and not clean_file_name.endswith(".py"):
                clean_file_name = f"{os.path.splitext(clean_file_name)[0]}.py"

            content = ""
            if "variable" in q_lower or "variable" in extra_instructions:
                var_match = re.search(r"(?:called|named)\s+([a-zA-Z_]\w*).*?(?:is\s+equal\s+to|=|equals)\s+(\d+|['\"][^'\"]*['\"])", q_lower)
                if var_match:
                    var_name, var_val = var_match.group(1), var_match.group(2)
                    content = f"# {clean_file_name} - Created by Libra\n{var_name} = {var_val}\nprint(f'{var_name} = {{{var_name}}}')\n"
                else:
                    content = f"# {clean_file_name} - Created by Libra\nx = 10\nprint(f'x = {{x}}')\n"
            elif clean_file_name.endswith(".py"):
                content = f"# {clean_file_name} - Created by Libra\nprint('Hello from Libra')\n"

            res = self.file_mgr.create_file(clean_file_name, content=content, dry_run=dry_run)
            self.session_state["last_action"] = "create_file"
            self.session_state["last_file_path"] = res.get("path")
            self.session_state["last_file_name"] = clean_file_name
            self.last_context["file"] = res.get("path") or clean_file_name

            plan_res = {
                "action": "create_file",
                "args": {"file_name": clean_file_name, "path": res.get("path"), "content": content},
                "status": res.get("status"),
                "path": res.get("path"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # 8.0.2 File Content Appending / Updating ("We can put an integer variable called x and x is equal to 10")
        has_file_context = bool(self.session_state.get("last_action") in ["create_file", "write_file"] or self.last_context.get("file"))
        file_edit_match = has_file_context and (
            re.search(r"\b(?:put|add|write|declare|set|insert)\s+(?:an?\s+)?(?:integer\s+|string\s+)?(?:variable|code|value)\b", q_lower)
            or re.search(r"\bwe\s+can\s+put\s+(.+)", q_lower)
        )
        if file_edit_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("write_file", client_scope=client_scope)
            var_match = re.search(r"(?:called|named)\s+([a-zA-Z_]\w*).*?(?:is\s+equal\s+to|=|equals)\s+(\d+|['\"][^'\"]*['\"])", q_lower)
            if var_match:
                v_name, v_val = var_match.group(1), var_match.group(2)
                code_content = f"{v_name} = {v_val}\nprint(f'{v_name} = {{{v_name}}}')"
                voice_confirm = f"Updated {os.path.basename(str(self.last_context.get('file', 'file')))} with integer variable {v_name} equals {v_val}."
            else:
                code_content = "x = 10\nprint(f'x = {x}')"
                voice_confirm = f"Updated {os.path.basename(str(self.last_context.get('file', 'file')))} with variable declaration."

            res = self.file_mgr.write_to_file(self.last_context.get("file"), content=code_content, mode="append", dry_run=dry_run)
            self.session_state["last_action"] = "write_file"
            self.session_state["last_file_path"] = res.get("path")
            self.last_context["file"] = res.get("path")

            plan_res = {
                "action": "write_file",
                "args": {"file": res.get("name"), "path": res.get("path"), "content": code_content},
                "status": "updated",
                "path": res.get("path"),
                "voice_response": voice_confirm
            }
            if not dry_run:
                self._record_turn(prompt, voice_confirm)
            return plan_res

        # 8.0.3 File Opening ("open test.py", "open the test.py file that you just created", "since you created that file, can you open it for me to see?")
        explicit_file_open = re.search(r"\b(?:open|show|reveal|view|see)\s+(?:the\s+|that\s+)?([a-zA-Z0-9_\-\.]+\.(?:py|txt|json|md|csv|html|js))\b", q_lower)
        named_file_open = re.search(r"\b(?:open|show|reveal|view|see)\s+(?:the\s+|that\s+)?(?:file|script)\s+([a-zA-Z0-9_\-\.]+)\b", q_lower)
        context_file_open = has_file_context and (
            re.search(r"\b(?:open|show|reveal|view|see)\s+(?:that\s+file|the\s+file|this\s+file|the\s+python\s+file|that\s+python\s+file|the\s+created\s+file|that\s+created\s+file)\b", q_lower)
            or re.search(r"\b(?:since\s+you\s+created\s+that\s+file|file\s+that\s+you\s+(?:just\s+)?created).*?open\b", q_lower)
            or re.search(r"^(?:since\s+you\s+created\s+that\s+file,?\s*)?(?:can\s+you\s+)?(?:open|show|reveal|view|see)\s+it(?:\s+for\s+me(?:\s+to\s+see)?)?[\.\?!]*$", q_lower)
            or (re.search(r"\b(?:open|show|reveal)\s+it\b", q_lower) and not any(k in q_lower for k in ["folder", "directory", "dir", "music", "song", "track", "steam", "game"]))
        )
        correction_file_open = (
            re.search(r"\b(?:no\s+i\s+mean|i\s+mean|i\s+meant)\b", q_lower)
            and (
                re.search(r"([a-zA-Z0-9_\-\.]+\.(?:py|txt|json|md|csv|html|js))\b", q_lower)
                or re.search(r"\b(?:the|that)?\s*(?:test\.py\s+)?file\s+(?:that\s+you\s+(?:just\s+)?created)\b", q_lower)
            )
        )
        if explicit_file_open or named_file_open or context_file_open or correction_file_open:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("open_file", client_scope=client_scope)
            if explicit_file_open:
                target_file_query = explicit_file_open.group(1).strip()
            elif named_file_open:
                target_file_query = named_file_open.group(1).strip()
            elif correction_file_open:
                m_corr = re.search(r"([a-zA-Z0-9_\-\.]+\.(?:py|txt|json|md|csv|html|js))\b", q_lower)
                target_file_query = m_corr.group(1).strip() if m_corr else (self.last_context.get("file") or "that file")
            else:
                target_file_query = self.last_context.get("file") or "that file"

            res = self.file_mgr.open_file(target_file_query, dry_run=dry_run)
            self.session_state["last_action"] = "open_file"
            self.session_state["last_file_path"] = res.get("path")
            self.last_context["file"] = res.get("path") or target_file_query

            plan_res = {
                "action": "open_file",
                "args": {"file": res.get("name") or target_file_query, "path": res.get("path")},
                "status": res.get("status"),
                "path": res.get("path"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.1 FILE & FOLDER MANAGEMENT (Voidtools Everything & Windows Explorer)
        # -------------------------------------------------------------
        # 8.1.1 Flexible Natural Folder Creation
        candidate_segments = [q_lower, cmd_query]
        for delim in [r"[.;]\s*", r",\s*(?:so|and\s+then|then)\s+", r"\s+so\s+"]:
            candidate_segments.extend(re.split(delim, q_lower))

        folder_create_data = None
        for segment in candidate_segments:
            seg = segment.strip().rstrip(".?!")
            seg_clean = re.sub(
                r"^(?:alright|okay\s+now|okay|ok|well|now|so|hey\s+libra|libra)?[\s,]+(?:how\s+about\s+(?:you\s+)?(?:try\s+to\s+)?|try\s+to\s+|could\s+you(?:\s+please)?|can\s+you(?:\s+please)?|would\s+you(?:\s+please)?|please|now\s+how\s+about\s+you|go\s+ahead\s+and)?\s*",
                "",
                seg
            ).strip()

            # Pattern A: (create|make|new|build|read) [a] [new] folder (called|named) [name] [on desktop]
            mA = re.search(r"(?:create|make|new|build|read)\s+(?:a\s+)?(?:new\s+)?folder\s+(?:called|named)\s+([a-z0-9_\-\s]+?)(?:\s+(?:on|in|at|inside)\s+(?:my\s+|the\s+)?(desktop|documents|downloads|pictures|[a-z0-9_\-\s]+))?$", seg_clean)
            if mA:
                folder_create_data = (mA.group(1), mA.group(2))
                break

            # Pattern B: (create|make|build) [a] [new] [name] folder [first|for me] [on desktop]
            mB = re.search(r"(?:create|make|build)\s+(?:a\s+)?(?:new\s+)?([a-z0-9_\-\s]+?)\s+folder(?:\s+first|\s+for\s+me)?(?:\s+(?:on|in|at|inside)\s+(?:my\s+|the\s+)?(desktop|documents|downloads|pictures))?$", seg_clean)
            if mB:
                folder_create_data = (mB.group(1), mB.group(2))
                break

            # Pattern C: (create|make|build|read) [a] [new] folder [name] [on desktop]
            mC = re.search(r"(?:create|make|build|read)\s+(?:a\s+)?(?:new\s+)?folder\s+([a-z0-9_\-\s]+?)(?:\s+(?:on|in|at|inside)\s+(?:my\s+|the\s+)?(desktop|documents|downloads|pictures|[a-z0-9_\-\s]+))?$", seg_clean)
            if mC:
                folder_create_data = (mC.group(1), mC.group(2))
                break

        if folder_create_data:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("create_folder", client_scope=client_scope)
            raw_name, parent_loc = folder_create_data
            clean_name = re.sub(r"\b(?:first|for\s+me|please|called|named|new)\b", "", raw_name, flags=re.IGNORECASE).strip()
            clean_name = re.sub(r"\s+on\s+(?:my\s+|the\s+)?desktop$", "", clean_name, flags=re.IGNORECASE).strip()
            clean_name = re.sub(r"\s+in\s+(?:my\s+|the\s+)?desktop$", "", clean_name, flags=re.IGNORECASE).strip()
            parent_target = (parent_loc or "desktop").strip().rstrip(".?!")
            parent_target = re.sub(r"^my\s+", "", parent_target)

            res = self.file_mgr.create_folder(clean_name, parent_location=parent_target, dry_run=dry_run)
            self.session_state["last_action"] = "create_folder"
            self.session_state["last_folder_path"] = res.get("path")
            self.session_state["last_folder_name"] = clean_name
            self.last_context["folder"] = res.get("path") or clean_name

            plan_res = {
                "action": "create_folder",
                "args": {"folder_name": clean_name, "parent": parent_target, "path": res.get("path")},
                "status": res.get("status"),
                "path": res.get("path"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # 8.1.2 Pronoun / Contextual Folder Follow-Up ("Open that folder for me", "Yeah, open it")
        is_pronoun_folder = (
            not has_file_context
            and (
                re.search(r"\b(?:open|show|reveal)\s+(?:that\s+folder|the\s+folder|this\s+folder)(?:\s+for\s+me)?[\.\?!]*$", q_lower)
                or re.search(r"^(?:yeah,?\s*|yes,?\s*|sure,?\s*|okay,?\s*)?(?:open|show|reveal)\s+it(?:\s+for\s+me)?[\.\?!]*$", q_lower)
                or re.search(r"^(?:yeah,?\s*|yes,?\s*|sure,?\s*|okay,?\s*)?(?:open|show|reveal)\s+(?:that|the|this)\s+folder(?:\s+for\s+me)?[\.\?!]*$", q_lower)
                or (re.search(r"\b(?:open|show|reveal)\s+it\b", q_lower) and not any(k in q_lower for k in ["music", "song", "track", "steam", "game"]))
            )
        )
        if is_pronoun_folder:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("open_folder", client_scope=client_scope)
            target_folder = (
                self.last_context.get("folder")
                or getattr(self.file_mgr, "last_folder_path", None)
                or getattr(self.file_mgr, "last_folder_name", None)
                or self.session_state.get("last_folder_path")
                or self.session_state.get("last_folder_name")
            )
            target_file = (
                self.last_context.get("file")
                or getattr(self.file_mgr, "last_file_path", None)
                or getattr(self.file_mgr, "last_file_name", None)
                or self.session_state.get("last_file_path")
                or self.session_state.get("last_file_name")
            )
            if target_file and not target_folder:
                res = self.file_mgr.open_file(target_file, dry_run=dry_run)
                self.session_state["last_action"] = "open_file"
                plan_res = {
                    "action": "open_file",
                    "args": {"file": res.get("name") or target_file, "path": res.get("path")},
                    "status": res.get("status"),
                    "path": res.get("path"),
                    "voice_response": res.get("voice_response")
                }
                if not dry_run:
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)

            res = self.file_mgr.open_in_explorer(target_folder or "that folder", dry_run=dry_run)
            self.last_context["folder"] = res.get("path") or target_folder or self.file_mgr.last_folder_name
            self.session_state["last_folder_path"] = res.get("path")
            self.session_state["last_folder_name"] = self.file_mgr.last_folder_name or target_folder
            plan_res = {
                "action": "open_folder",
                "args": {"folder": self.file_mgr.last_folder_name or target_folder or "that folder", "path": res.get("path")},
                "status": res.get("status"),
                "path": res.get("path"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self.session_state["last_action"] = "open_folder"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # 8.1.3 Standard Named Folder Opening
        open_folder_match = (
            re.search(r"(?:open|show|reveal|find|locate)\s+(?:a\s+|the\s+|that\s+)?(?:folder|directory|dir)?\s*(?:called|named)?\s*([a-zA-Z0-9_\-\s]+?)\s*(?:folder|directory|dir|in\s+file\s+explorer|in\s+explorer)[\.\?!]*$", cmd_query)
            or re.search(r"(?:open|show|reveal|find|locate)\s+(?:the\s+|that\s+)?(program files|program files \(x86\)|programs file|program file|desktop|documents|downloads|pictures|music|videos)\s*(?:folder)?[\.\?!]*$", cmd_query)
            or re.search(r"(?:open|show|reveal|find|locate)\s+(?:that\s+|the\s+)?([a-zA-Z0-9_\-\s]+?)\s+on\s+here[\.\?!]*$", cmd_query)
            or re.search(r"(?:open|find|locate)\s+(?:a\s+)?folder(?:\s+called|\s+named)?\s+(.+)[\.\?!]*$", cmd_query)
            or re.search(r"(?:show|reveal)\s+(.+?)\s+in\s+file\s+explorer[\.\?!]*$", cmd_query)
            or re.search(r"(?:open|show|reveal|find|locate)\s+(?:a\s+|the\s+|that\s+)?(?:folder|directory|dir)?\s*(?:called|named)?\s*([a-zA-Z0-9_\-\s]+?)\s*(?:folder|directory|dir|in\s+file\s+explorer|in\s+explorer)[\.\?!]*$", q_lower)
            or re.search(r"(?:open|show|reveal|find|locate)\s+(?:the\s+|that\s+)?(program files|program files \(x86\)|programs file|program file|desktop|documents|downloads|pictures|music|videos)\s*(?:folder)?[\.\?!]*$", q_lower)
            or re.search(r"(?:open|show|reveal|find|locate)\s+(?:that\s+|the\s+)?([a-zA-Z0-9_\-\s]+?)\s+on\s+here[\.\?!]*$", q_lower)
            or re.search(r"(?:open|find|locate)\s+(?:a\s+)?folder(?:\s+called|\s+named)?\s+(.+)[\.\?!]*$", q_lower)
            or re.search(r"(?:show|reveal)\s+(.+?)\s+in\s+file\s+explorer[\.\?!]*$", q_lower)
        )
        if open_folder_match and not re.search(r"\b(?:create|make|read)\s+folder\b", q_lower):
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("open_folder", client_scope=client_scope)
            folder_target = open_folder_match.group(1).strip().rstrip(".?!")
            folder_target = re.sub(r"^(?:called|named|folder\s+called|folder\s+named)\s+", "", folder_target, flags=re.IGNORECASE).strip()
            folder_target = re.sub(r"^(?:a\s+|the\s+|that\s+)?folder\s+", "", folder_target, flags=re.IGNORECASE).strip()
            active_candidates = self.session_mgr.get_candidates() or self.session_state.get("candidates") or []
            if len(active_candidates) >= 2:
                ambig = self.clarifier.check_ambiguity(
                    "open_folder",
                    {"folder": folder_target},
                    {"candidates": active_candidates}
                )
                if ambig and ambig.get("is_ambiguous") and ambig.get("options"):
                    self.pending_clarification = ambig
                    plan_res = {
                        "action": "clarify_intent",
                        "original_intent": "open_folder",
                        "args": {"folder": folder_target},
                        "is_ambiguous": True,
                        "ambiguity_score": ambig.get("ambiguity_score", 0.85),
                        "options": ambig.get("options", []),
                        "option_names": ambig.get("option_names", []),
                        "voice_response": ambig.get("question")
                    }
                    return self._process_response(plan_res, prompt, dry_run=dry_run)

            res = self.file_mgr.open_in_explorer(folder_target, dry_run=dry_run)
            self.last_context["folder"] = res.get("path") or folder_target
            plan_res = {
                "action": "open_folder",
                "args": {"folder": folder_target, "path": res.get("path")},
                "status": res.get("status"),
                "path": res.get("path"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self.session_state["last_action"] = "open_folder"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.2 APP CONTROL (Close Evaluated Strictly BEFORE Open)
        # -------------------------------------------------------------
        # 8.2A CLOSE APP — Must NEVER fall through to launching any app
        _NON_APP_CLOSE_TARGETS = {
            "you", "me", "him", "her", "them", "us", "myself", "yourself",
            "himself", "herself", "themselves", "everyone", "everybody",
            "someone", "somebody", "anyone", "anybody", "nobody", "no one",
            "time", "some time", "it up", "vibe", "mood",
        }
        close_app_match = not any(w in q_lower for w in ["skill", "learn", "teach", "how to"]) and (
            re.search(r"^(?:(?:okay|alright|now|first|please|can\s+you(?:\s+please)?|i\s+want\s+you\s+to|i\s+want\s+to)\s+)*\b(?:close|shut\s+down|exit|kill|terminate)\s+(?:the\s+)?(.+?)(?:\s+for\s+me|\s+right\s+now|\s+now|\s+immediately|\s+asap|\s+thank\s+you)*[\.\?!]*$", cmd_query)
            or re.search(r"\b(?:close|shut\s+down|exit|kill|terminate)\s+(?:the\s+)?([a-zA-Z0-9_\-\s]+?)(?:\s+for\s+me|\s+right\s+now|\s+now|\s+immediately|\s+asap|\s+thank\s+you)*[\.\?!]*$", cmd_query)
            or re.search(r"\b(?:close|shut\s+down|exit|kill|terminate)\s+(?:the\s+)?([a-zA-Z0-9_\-\s]+?)(?:\s+for\s+me|\s+right\s+now|\s+now|\s+immediately|\s+asap|\s+thank\s+you)*[\.\?!]*$", q_lower)
        )
        close_target = ""
        if close_app_match:
            close_target = close_app_match.group(1).strip()
            close_target = re.sub(r"[\.\?!]+$", "", close_target).strip()
            close_target = re.sub(r"\s+(?:for\s+me|thank\s+you|thanks|please|right\s+now|now|immediately|asap)$", "", close_target, flags=re.IGNORECASE).strip()
            close_target = re.sub(r"\s+(?:for\s+me|thank\s+you|thanks|please|right\s+now|now|immediately|asap)$", "", close_target, flags=re.IGNORECASE).strip()
            close_target = re.sub(r"^(?:my|the)\s+", "", close_target, flags=re.IGNORECASE).strip()
            ct_low = close_target.lower()
            # Ignore conversational expressions like "I'm gonna kill you" or "kill time"
            if (
                not ct_low
                or ct_low in _NON_APP_CLOSE_TARGETS
                or ct_low.startswith("you ")
                or re.search(r"\b(?:gonna|going\s+to|wanna|want\s+to)\s+kill\s+(?:you|me|him|her|them|us)\b", q_lower)
            ):
                close_app_match = False

        if close_app_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("close_app", client_scope=client_scope)
            # STT hallucination guard for voice close commands
            stt_close_block = self._check_stt_hallucination_guard(
                prompt,
                input_source=input_source,
                stt_meta=stt_meta,
                is_fuzzy=False,
            )
            if stt_close_block:
                record_app_audit_event(
                    event="close_blocked",
                    outcome="blocked",
                    raw_trigger=prompt,
                    route="llm.close_app",
                    requested_target=close_target,
                    resolved_app=None,
                    match_type="stt_blocked",
                    fuzzy_score=0.0,
                    dry_run=dry_run,
                    detail=f"stt_hallucination_guard:{stt_close_block}",
                    audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                )
                return {
                    "action": "chat",
                    "status": "stt_guard_ignored",
                    "blocked_by_stt_guard": True,
                    "stt_guard_reason": stt_close_block,
                    "args": {},
                    "voice_response": "I didn't catch a clear close command—please repeat which app you want me to close.",
                }

            target = close_target
            t_low = target.lower()
            if any(k in t_low for k in ["this card", "this cord", "dis card", "discord"]):
                target = "discord"
            elif t_low in ["this", "this app", "this window", "active", "it", "current window", "active window", "process", "the process"]:
                target = "active"
            plan_res = {"action": "close_app", "args": {"app_name": target, "target": target, "target_app": target}, "target": target, "target_app": target}
            if not dry_run:
                success = False
                msg = ""
                if target == "active":
                    success, msg = self.dispatcher.close_app("active", dry_run=False, raw_trigger=prompt, route="llm.close_app")
                    if not success and self.session_state.get("last_target"):
                        fallback_t = self.session_state["last_target"]
                        success, msg = self.dispatcher.close_app(fallback_t, dry_run=False, raw_trigger=prompt, route="llm.close_app_fallback")
                else:
                    actual_target = self.session_state.get("last_target") if target == "it" else target
                    success, msg = self.dispatcher.close_app(actual_target or target, dry_run=False, raw_trigger=prompt, route="llm.close_app")
                if success and target != "active" and target in self.session_state["active_apps"]:
                    self.session_state["active_apps"].remove(target)
                plan_res["status"] = (
                    "success"
                    if success
                    else ("blocked" if "protected" in (msg or "").lower() else "not_found")
                )
                plan_res["voice_response"] = normalize_for_tts(msg)
            else:
                ok_dry, dry_msg = self.dispatcher.close_app(target, dry_run=True, raw_trigger=prompt, route="llm.close_app")
                plan_res["status"] = "dry_run" if ok_dry else "blocked"
                plan_res["voice_response"] = (
                    dry_msg
                    if not ok_dry
                    else (f"Terminated {target}." if target != "active" else "Process terminated immediately.")
                )
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.9.1 CAMERA SNAPSHOT (Local-First Main PC Webcam Vision)
        # -------------------------------------------------------------
        camera_snapshot_match = (
            not self._is_close_or_negated_launch(q_lower, cmd_query)
            and (
                re.search(
                    r"\b(?:camera\s+snapshot|webcam\s+snapshot|webcam\s+(?:photo|picture|image))\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:open|launch|start|use|turn\s+on|activate|check|inspect|analyze)\s+(?:my\s+|the\s+)?(?:webcam|web\s*cam|pc\s+camera|camera)\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:look|see|peek)\s+(?:through|via|with|on|at)\s+(?:my\s+|the\s+)?(?:webcam|web\s*cam|camera)\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:what(?:'s|\s+is|\s+do\s+you\s+see|\s+can\s+you\s+see)\s+(?:on|through|via|in\s+front\s+of)\s+(?:my\s+|the\s+)?(?:webcam|web\s*cam|camera))\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:take|capture|snap|grab)\s+(?:a\s+|an\s+)?(?:snapshot|photo|picture|frame|image)\s+(?:with|from|on|via|using)\s+(?:my\s+|the\s+)?(?:webcam|web\s*cam|camera)\b",
                    q_lower,
                )
            )
        )
        if camera_snapshot_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("camera_snapshot", client_scope=client_scope)
            from tools.camera_tool import handle_camera_query

            cam_res = handle_camera_query(
                prompt=prompt,
                client_scope=client_scope,
                dry_run=dry_run,
                model_manager=getattr(self, "model_mgr", None) or getattr(self, "model_manager", None),
                cloud_coach=getattr(self, "cloud_coach", None),
            )
            plan_res = {
                "action": "camera_snapshot",
                "args": {"prompt": prompt},
                "status": cam_res.get("status", "analyzed"),
                "voice_response": cam_res.get("voice_response", ""),
                "vision_response": cam_res.get("vision_response", ""),
                "provider": cam_res.get("provider", "none"),
                "snapshot_path": cam_res.get("snapshot_path", ""),
                "escalated": bool(cam_res.get("escalated", False)),
            }
            if cam_res.get("error"):
                plan_res["error"] = cam_res["error"]
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # 8.2B OPEN APP — Requires explicit anchored launch intent ("open/launch/start <app>")
        # fast path: anchored start-of-command only; see core/command_normalizer.py
        known_apps_llm = {app: app for app in getattr(self.dispatcher, "ALLOWLIST", set())}
        known_apps_llm["chrome"] = "chrome"
        known_apps_llm["google chrome"] = "chrome"
        disc = getattr(self.dispatcher, "discovery", None)
        if disc and hasattr(disc, "ACRONYM_MAP"):
            for k in disc.ACRONYM_MAP:
                if k not in known_apps_llm:
                    known_apps_llm[k] = k

        is_close_or_negated = self._is_close_or_negated_launch(q_lower, cmd_query)
        matched_target = (
            _should_fast_path_open_app(cmd_query or prompt, known_apps_llm)
            if not is_close_or_negated
            else None
        )
        open_app_match = (
            not is_close_or_negated
            and (
                re.search(r"^(?:please\s+)?(?:launch|open|start|fire\s+up|boot\s+up|spin\s+up)\s+(.+?)[\.\?!]*$", cmd_query)
                or re.search(r"^(?:please\s+)?(?:launch|open|start|fire\s+up|boot\s+up|spin\s+up)\s+(.+?)[\.\?!]*$", q_lower)
            )
        )
        raw_app = ""
        if matched_target:
            raw_app = matched_target
            open_app_match = True
        elif open_app_match:
            raw_app = open_app_match.group(1).strip()
            # Strip trailing conversational politeness / suffixes (e.g. ", can you", "for me", "please", "now")
            raw_app = re.sub(
                r"(?:[,\s]+(?:on\s+(?:my\s+|the\s+)?(?:pc|computer)|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?|if\s+you\s+can|for\s+me|please|thanks|thank\s+you|right\s+now|now|immediately|asap|again))+\s*[\.\?!]*$",
                "",
                raw_app,
                flags=re.IGNORECASE,
            ).strip().rstrip(".?!")

        if open_app_match:
            # Reject tentative/deferred conversational utterances when only caught by the fallback regex
            # (e.g. "I want to open Spotify later maybe" -> fall through to Ollama chat).
            if not matched_target:
                tentative_deferral_re = re.compile(
                    r"\b(?:maybe|later|sometime|eventually|probably|possibly|thinking\s+about)\b",
                    re.IGNORECASE,
                )
                if tentative_deferral_re.search(q_lower) or tentative_deferral_re.search(raw_app):
                    open_app_match = False

        if open_app_match:
            # ABSOLUTE SAFETY GUARD: If raw_app targets webcam / camera snapshot, never dispatch as open_app!
            raw_app_low = raw_app.lower().strip()
            if (
                any(w in raw_app_low for w in ["webcam", "web cam", "camera snapshot", "webcam snapshot"])
                or raw_app_low in ("camera", "my camera", "the camera", "pc camera")
            ):
                open_app_match = False

            # ABSOLUTE SAFETY GUARD: If raw_app contains security scan keywords, delegate to virus scanner!
            if any(w in raw_app.lower() for w in ["security scan", "virus scan", "malware scan", "scan for viruses", "scan on", "scan for", "security test"]):
                open_app_match = False

            # ABSOLUTE SAFETY GUARD: If user is asking to click a button, icon, or screen element, delegate to GUI control!
            if (
                re.search(r"\b(?:click|double\s+click|right\s+click|press|tap)\b", q_lower)
                or any(w in raw_app.lower() for w in ["button", "icon", "checkbox", "on my screen", "on the screen", "click it", "click that"])
                or any(w in q_lower for w in ["button on my screen", "launch button", "green launch button", "start button"])
            ):
                open_app_match = False

        if open_app_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("open_app", client_scope=client_scope)
            # Strip prefixes like "up ", "my ", "the ", "app "
            raw_app = re.sub(r"^(?:up\s+|my\s+|the\s+|app\s+)+", "", raw_app, flags=re.IGNORECASE).strip()
            raw_app = re.sub(r"\s+(?:app|application)$", "", raw_app, flags=re.IGNORECASE).strip()

            # ABSOLUTE SAFETY GUARD: If raw_app contains "folder" or "directory", it is NEVER an app!
            if any(w in raw_app.lower() for w in ["folder", "directory", "dir"]):
                res = self.file_mgr.open_in_explorer(raw_app, dry_run=dry_run)
                self.last_context["folder"] = res.get("path") or raw_app
                plan_res = {
                    "action": "open_folder",
                    "args": {"folder": raw_app, "path": res.get("path")},
                    "status": res.get("status"),
                    "path": res.get("path"),
                    "voice_response": res.get("voice_response")
                }
                if not dry_run:
                    self.session_state["last_action"] = "open_folder"
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)

            # Guard: If query expresses music playback on Spotify ("open my spotify to play music", "play some music")
            # Pure desktop app launch ("open Spotify", "launch Spotify", "start Spotify") falls through to open_app!
            clean_low = raw_app.lower()
            is_spotify_music_request = bool(
                re.search(r"\b(?:music|song|songs|track|tracks|play|place|listen|album|artist|playlist)\b", clean_low)
            )
            query_target = re.sub(r"\b(?:open|launch|start|play|place|my|the|spotify|some|a|music|song|and|to|on|in|from)\b", "", clean_low).strip()
            if clean_low in ["music", "some music", "a song"] or ("spotify" in clean_low and is_spotify_music_request):
                sp_res = self.spotify_agent.play_query(query_target, dry_run=dry_run)
                if sp_res.get("status") in ("api_unavailable", "auth_required") and self._is_generic_spotify_launch_request(prompt, query_target):
                    return self._dispatch_safe_app_launch(
                        "spotify",
                        prompt=prompt,
                        route="llm.spotify_launch_fallback",
                        dry_run=dry_run,
                        input_source=input_source,
                        stt_meta=stt_meta,
                    )
                if sp_res.get("status") == "ambiguous":
                    self.pending_connector_disambiguation = {
                        "tool_name": "spotify_control",
                        "connector": "spotify",
                        "spotify_action": "play",
                        "matches": sp_res.get("matches", []),
                    }
                plan_res = {
                    "action": "spotify_play",
                    "args": {"query": query_target},
                    "query": query_target,
                    "status": sp_res.get("status"),
                    "verified": sp_res.get("verified", False),
                    "uri": sp_res.get("uri"),
                    "device": sp_res.get("device"),
                    "voice_response": sp_res.get("voice_response")
                }
                self.session_state["last_connector"] = "spotify"
                self.session_state["last_spotify_action"] = "play"
                if query_target:
                    self.session_state["last_spotify_query"] = query_target
                if not dry_run:
                    self.session_state["last_action"] = "spotify_play"
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)

            # Guard: Google Chrome multi-profile discovery & launching (including 'google' alias and 'first account in chrome')
            chrome_profile_match = (
                clean_low in ["chrome", "google chrome", "google"]
                or clean_low.startswith(("chrome ", "google chrome ", "google "))
                or (
                    ("account" in clean_low or "profile" in clean_low)
                    and ("chrome" in clean_low or "google" in clean_low)
                )
                or (
                    self.pending_chrome_profile is not None
                    and any(w in clean_low for w in ["first", "second", "1st", "2nd", "account", "profile", "chuah", "paris", "one", "two"])
                )
            )
            if chrome_profile_match:
                stt_chrome_block = self._check_stt_hallucination_guard(
                    prompt,
                    input_source=input_source,
                    stt_meta=stt_meta,
                    is_fuzzy=False,
                )
                if stt_chrome_block:
                    record_app_audit_event(
                        event="launch_blocked",
                        outcome="blocked",
                        raw_trigger=prompt,
                        route="llm.open_app_chrome",
                        requested_target=raw_app,
                        resolved_app="Google Chrome",
                        match_type="stt_blocked",
                        fuzzy_score=1.0,
                        dry_run=dry_run,
                        detail=f"stt_hallucination_guard:{stt_chrome_block}",
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    return {
                        "action": "chat",
                        "status": "stt_guard_ignored",
                        "blocked_by_stt_guard": True,
                        "stt_guard_reason": stt_chrome_block,
                        "args": {},
                        "voice_response": "I didn't catch a clear launch command—please repeat if you want me to open Chrome.",
                    }

                chrome_profiles = self.chrome_mgr.get_profiles()
                specific_profile = None
                if len(chrome_profiles) >= 1:
                    specific_profile = (
                        self.chrome_mgr.resolve_profile(prompt)
                        or self.chrome_mgr.resolve_profile(raw_app)
                        or self.chrome_mgr.resolve_profile(clean_low)
                    )

                if specific_profile:
                    p_dir = specific_profile["dir"]
                    p_name = specific_profile["name"]
                    self.pending_chrome_profile = None
                    if not dry_run:
                        self.chrome_mgr.launch_chrome(p_dir, dry_run=False)
                        if hasattr(self, "gui_control") and self.gui_control:
                            p_idx = 0 if any(w in q_lower for w in ["first", "1st", "one"]) else 1
                            self.gui_control.select_chrome_profile_ui(p_idx, dry_run=False)
                        if "chrome" not in self.session_state["active_apps"]:
                            self.session_state["active_apps"].append("chrome")
                        self.session_state["last_target"] = "chrome"
                        self.session_state["last_action"] = "open_app"
                    record_app_audit_event(
                        event="launch",
                        outcome="dry_run" if dry_run else "success",
                        raw_trigger=prompt,
                        route="llm.open_app_chrome",
                        requested_target=raw_app,
                        resolved_app=f"Google Chrome ({p_name})",
                        resolved_target="chrome.exe",
                        match_type="exact",
                        fuzzy_score=1.0,
                        is_game=False,
                        dry_run=dry_run,
                        detail=f"profile={p_dir}",
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    plan_res = {
                        "action": "open_app",
                        "app_id": "chrome",
                        "profile": specific_profile,
                        "status": "success",
                        "voice_response": f"Launching Google Chrome with the {p_name} profile."
                    }
                    if not dry_run:
                        self._record_turn(prompt, plan_res["voice_response"])
                    return self._process_response(plan_res, prompt, dry_run=dry_run)
                elif len(chrome_profiles) > 1:
                    names = [p["name"] for p in chrome_profiles]
                    names_str = " or ".join(names[:3])
                    self.pending_chrome_profile = chrome_profiles
                    if not dry_run:
                        self.chrome_mgr.launch_chrome(chrome_profiles[0]["dir"], dry_run=False)
                        if "chrome" not in self.session_state["active_apps"]:
                            self.session_state["active_apps"].append("chrome")
                        self.session_state["last_target"] = "chrome"
                        self.session_state["last_action"] = "open_app"
                    record_app_audit_event(
                        event="launch",
                        outcome="dry_run" if dry_run else "success",
                        raw_trigger=prompt,
                        route="llm.open_app_chrome",
                        requested_target=raw_app,
                        resolved_app="Google Chrome",
                        resolved_target="chrome.exe",
                        match_type="exact",
                        fuzzy_score=1.0,
                        is_game=False,
                        dry_run=dry_run,
                        detail="multi_profile_prompt",
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    plan_res = {
                        "action": "open_app",
                        "app_id": "chrome",
                        "profiles": chrome_profiles,
                        "status": "success",
                        "voice_response": f"Google Chrome opened. Which account would you like to use — {names_str}?"
                    }
                    if not dry_run:
                        self._record_turn(prompt, plan_res["voice_response"])
                    return self._process_response(plan_res, prompt, dry_run=dry_run)
                else:
                    if not dry_run:
                        self.chrome_mgr.launch_chrome(dry_run=False)
                        if "chrome" not in self.session_state["active_apps"]:
                            self.session_state["active_apps"].append("chrome")
                        self.session_state["last_target"] = "chrome"
                        self.session_state["last_action"] = "open_app"
                    record_app_audit_event(
                        event="launch",
                        outcome="dry_run" if dry_run else "success",
                        raw_trigger=prompt,
                        route="llm.open_app_chrome",
                        requested_target=raw_app,
                        resolved_app="Google Chrome",
                        resolved_target="chrome.exe",
                        match_type="exact",
                        fuzzy_score=1.0,
                        is_game=False,
                        dry_run=dry_run,
                        detail="default_profile",
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    plan_res = {
                        "action": "open_app",
                        "args": {"app_name": "chrome", "app_id": "chrome", "target_app": "chrome"},
                        "app_id": "chrome",
                        "status": "success",
                        "voice_response": "Launching Google Chrome."
                    }
                    if not dry_run:
                        self._record_turn(prompt, plan_res["voice_response"])
                    return self._process_response(plan_res, prompt, dry_run=dry_run)

            # Guard: workspace mode or game mode commands are delegated to their dedicated sections
            if not (re.search(r"\b(?:coding|study|gaming)\s+(?:mode|workspace)\b", raw_app) or raw_app in ["game mode", "mode"]):
                return self._dispatch_safe_app_launch(
                    raw_app,
                    prompt=prompt,
                    route="llm.open_app_explicit",
                    dry_run=dry_run,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )

        # -------------------------------------------------------------
        # 8.5 SYSTEM TELEMETRY & WINDOW INSPECTION
        # -------------------------------------------------------------
        system_status_match = (
            re.search(r"\b(?:system\s+status|cpu(?:\s+and\s+ram)?|ram\s+usage|memory\s+usage|vram\s+usage|gpu\s+status)\b", q_lower)
            or re.search(r"\bhow\s+much\s+(?:ram|cpu|memory|vram)\b", q_lower)
            or re.search(r"\b(?:what\s+windows|which\s+windows|list\s+windows|open\s+windows)\b", q_lower)
            or re.search(r"\bcheck\s+(?:my\s+)?(?:system|hardware|specs|ram|cpu|gpu|vitals)\b", q_lower)
            or re.search(r"\b(?:check|show|get)\s+(?:system\s+)?vitals\b", q_lower)
            or re.search(r"\bhow\s+hot\s+is\s+my\s+(?:gpu|cpu|pc)\b", q_lower)
        )
        if system_status_match:
            if client_scope == "remote_web":
                return self._sandbox_blocked_response("system_status", client_scope=client_scope)
            is_windows = bool(re.search(r"\b(?:windows?|apps?)\b", q_lower) and not re.search(r"\b(?:cpu|ram|memory|gpu|vram|status)\b", q_lower))
            sub_type = "windows" if is_windows else "metrics"
            plan_res = {
                "action": "system_status",
                "args": {"type": sub_type, "query": cleaned_query},
                "sub_type": sub_type
            }
            if not dry_run:
                if sub_type == "windows":
                    open_wins = self.monitor.list_open_windows()
                    if open_wins:
                        msg = f"You have {len(open_wins)} visible windows open: " + ", ".join(open_wins[:5]) + "."
                    else:
                        msg = "There are currently no active visible foreground windows."
                else:
                    metrics = self.monitor.get_system_metrics()
                    msg = f"Current system status: {metrics['summary']}"
                plan_res["voice_response"] = normalize_for_tts(msg)
                self.session_state["last_action"] = "system_status"
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 8.7 GAME / GAMING MODE TOGGLE (VRAMAutoGovernor + ModelManager)
        # -------------------------------------------------------------
        gm_prefix_match = re.search(
            r"^(?:please\s+)?(enable|turn\s+on|activate|enter|disable|turn\s+off|deactivate|exit)\s+gam(?:e|ing)\s+mode[\.\?!]*$",
            q_lower,
        )
        gm_suffix_match = re.search(
            r"^(?:please\s+)?(?:set\s+|switch\s+)?gam(?:e|ing)\s+mode(?:\s+to)?\s+(on|off|auto|automatic)[\.\?!]*$",
            q_lower,
        )
        if gm_prefix_match or gm_suffix_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("toggle_game_mode", client_scope=client_scope)
            if gm_suffix_match:
                mode_word = gm_suffix_match.group(1).strip()
                if mode_word in ("auto", "automatic"):
                    override_mode = "auto"
                    enabled = False
                elif mode_word == "on":
                    override_mode = "on"
                    enabled = True
                else:
                    override_mode = "off"
                    enabled = False
            else:
                action_word = gm_prefix_match.group(1).strip()
                enabled = action_word in ["enable", "turn on", "activate", "enter"]
                override_mode = "on" if enabled else "off"

            if getattr(self, "vram_governor", None):
                self.vram_governor.set_override_mode(override_mode, dry_run=dry_run)
            res = self.model_mgr.set_game_mode(enabled, dry_run=dry_run)
            if override_mode == "auto":
                status_val = "game_mode_auto"
                voice_val = "Gaming mode set to automatic detection."
            else:
                status_val = res.get("status")
                voice_val = res.get("voice_response")
            plan_res = {
                "action": "toggle_game_mode",
                "args": {"enabled": enabled, "mode": override_mode},
                "status": status_val,
                "voice_response": voice_val,
            }
            if not dry_run:
                self.session_state["last_action"] = "toggle_game_mode"
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 8.8 DEEP RESEARCH (Multi-Model Swapper: qwen3:14b with think=True)
        # -------------------------------------------------------------
        deep_res_match = (
            re.search(r"^(?:please\s+)?(?:do\s+a\s+)?(?:deep\s+research(?:\s+on)?|heavy\s+research(?:\s+on)?|think\s+deeply\s+about|analyze\s+in\s+depth(?:\s+about)?)\s+(.+)[\.\?!]*$", q_lower)
            or re.search(r"\bdeep\s+research(?:\s+on)?\s+(.+)[\.\?!]*$", q_lower)
        )
        if deep_res_match:
            if getattr(self, "vram_governor", None) and self.vram_governor.is_gaming_lite_mode():
                return self._gaming_deferred_response("deep_research")
            topic = deep_res_match.group(1).strip().rstrip(".?!")
            model_spec = self.model_mgr.acquire_model("heavy_research", dry_run=dry_run)
            plan_res = {
                "action": "deep_research",
                "args": {"query": topic, "model_spec": model_spec},
                "profile": "heavy_research",
                "model": model_spec.get("requested_model", "qwen3:14b"),
                "topic": topic
            }
            if not dry_run:
                res_data = self.execute_research(topic, prompt=prompt)
                voice_raw = res_data.get("voice_response", "")
                voice_clean = re.sub(r"<think>.*?</think>", "", voice_raw, flags=re.DOTALL).strip() or voice_raw
                plan_res["voice_response"] = normalize_for_tts(voice_clean)
                plan_res["sources"] = res_data.get("sources", [])
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                plan_res["voice_response"] = f"Executing deep research on {topic} with {model_spec.get('requested_model', 'qwen3:14b')}."
            return plan_res

        # -------------------------------------------------------------
        # 8.9 LOCAL SCREEN VISION INSPECTION
        # -------------------------------------------------------------
        screen_match = (
            re.search(
                r"\b(?:look\s+at\s+my\s+screen|what\s+is\s+(?:on|showing\s+on|visible\s+on)\s+my\s+screen|what\s+is\s+my\s+screen\s+showing|what's\s+the\s+first\s+thing\s+that\s+you\s+see\s+on\s+my\s+screen|what\s+do\s+you\s+see\s+on\s+my\s+screen|see\s+on\s+my\s+screen|can\s+you\s+see\s+my\s+screen|can\s+you\s+see\s+(?:it|this)\s+properly|read\s+(?:the\s+error|the\s+text|what's)\s+on\s+my\s+screen|analyze\s+my\s+screen|check\s+my\s+screen)\b",
                q_lower,
            )
            or re.search(
                r"\b(?:can\s+you\s+see\s+my\s+(?:in-game\s+name|ign|name|username)|what\s+is\s+my\s+(?:in-game\s+name|ign)|what\s+is\s+my\s+name\s+in(?:\s+the)?\s+game|see\s+my\s+in-game\s+name|check\s+my\s+in-game\s+name)\b",
                q_lower,
            )
            or (
                self.session_state.get("last_action") == "analyze_screen"
                and any(w in q_lower for w in ["see that", "see it", "see my", "showing", "in-game", "game name", "ign", "screen", "window", "league", "photo", "folder"])
            )
        )
        if screen_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("analyze_screen", client_scope=client_scope)
            if getattr(self, "vram_governor", None) and self.vram_governor.is_gaming_lite_mode():
                return self._gaming_deferred_response("analyze_screen")
            w_info = self.window_engine.get_active_window_info(dry_run=dry_run)
            res = self.model_mgr.analyze_screen(prompt, window_info=w_info, dry_run=dry_run)
            plan_res = {
                "action": "analyze_screen",
                "args": {"prompt": prompt, "active_window": w_info.get("app_label")},
                "status": res.get("status"),
                "voice_response": res.get("voice_response")
            }
            if not dry_run:
                self.session_state["last_action"] = "analyze_screen"
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 8.9.2 DIRECT GUI MOUSE & KEYBOARD CONTROL + SET-OF-MARK (Phase 2)
        # -------------------------------------------------------------
        gui_click_match = (
            re.search(r"\b(?:click|double\s+click|right\s+click)\s+(?:on\s+)?(?:the\s+)?(.+?)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:can\s+you\s+)?(?:help\s+me\s+(?:to\s+)?)?(?:click|double\s+click|right\s+click)\s+(?:on\s+)?(?:the\s+)?(.+?)[\.\?!]*$", q_lower)
            or (re.search(r"\b(?:click|press|tap)\s+it\b", q_lower) and not any(w in q_lower for w in ["screen showing", "in-game name"]))
        )
        if gui_click_match and not any(w in q_lower for w in ["screen showing", "in-game name", "error"]):
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("gui_action", client_scope=client_scope)
            raw_target = gui_click_match.group(1).strip() if (hasattr(gui_click_match, "group") and gui_click_match.lastindex) else "it"
            raw_target = re.sub(r"(?:for\s+me|please|thanks|right\s+now|now|if\s+you\s+can)+$", "", raw_target).strip().rstrip(".?!")
            target = raw_target
            if target in ["it", "that", "this", "it for me", "that for me", "the button", "button"]:
                elem_match = re.search(r"(?:there's|there is|see|found|spot)?\s*(?:a|an|the)?\s*([a-z0-9\s_-]+(?:button|icon|box|checkbox|toggle|link|menu|tab|item))\b", q_lower)
                if elem_match:
                    target = elem_match.group(1).strip()
                    target = re.sub(r"^(?:there'?s\s+|there\s+is\s+|see\s+|found\s+)?(?:a\s+|an\s+|the\s+)?", "", target).strip()

            if any(w in target for w in ["first account", "second account", "first profile", "second profile"]):
                idx = 0 if any(w in target for w in ["first", "1st", "1"]) else 1
                gui_res = self.gui_control.select_chrome_profile_ui(idx, dry_run=dry_run)
                plan_res = {
                    "action": "gui_action",
                    "args": {"sub_action": "select_profile", "index": idx},
                    "status": gui_res.get("status"),
                    "voice_response": gui_res.get("voice_response")
                }
                if not dry_run:
                    self.session_state["last_action"] = "gui_action"
                    self._record_turn(prompt, plan_res["voice_response"])
                return plan_res
            else:
                # Set-of-Mark (SoM) Visual Grounding (Phase 2)
                som_path, mark_dict = self.spatial.capture_and_annotate(mode="som")
                btn = "right" if "right click" in q_lower else "left"
                clicks = 2 if "double click" in q_lower else 1
                located = self.model_mgr.locate_ui_mark(target, mark_dict, som_image_path=som_path, dry_run=dry_run)
                if located.get("status") == "located" and located.get("mark_id") is not None:
                    mid = located["mark_id"]
                    gui_res = self.gui_control.click_mark(mid, mark_dict, button=btn, clicks=clicks, dry_run=dry_run)
                    plan_res = {
                        "action": "gui_action",
                        "args": {"sub_action": "click_mark", "mark_id": mid, "target": target},
                        "status": gui_res.get("status"),
                        "voice_response": gui_res.get("voice_response")
                    }
                    if not dry_run:
                        self.session_state["last_action"] = "gui_action"
                        self._record_turn(prompt, plan_res["voice_response"])
                    return plan_res
                else:
                    plan_res = {
                        "action": "gui_action",
                        "args": {"sub_action": "click_mark", "target": target},
                        "status": "not_located",
                        "voice_response": f"I couldn't locate the {target} on your screen."
                    }
                    if not dry_run:
                        self.session_state["last_action"] = "gui_action"
                        self._record_turn(prompt, plan_res["voice_response"])
                    return plan_res

        # -------------------------------------------------------------
        # 8.9.5 ACTIVE-WINDOW CONTEXT AWARENESS (v10.0)
        # -------------------------------------------------------------
        active_window_match = (
            "clipboard" not in q_lower
            and not self.attached_file_path
            and (
                re.search(
                    r"\b(?:what\s+(?:am\s+i|a\s+man|i'm|i\s+am|im)\s+(?:working|walking|workin|focusing|focused)\s+on|what\s+(?:(?:application|app|game)?\s*(?:window)?\s*)?(?:am\s+i|i'm|i\s+am|im)\s+(?:currently\s+)?(?:looking\s+at|viewing|doing|in|playing)|what\s+(?:window|app|application|game)\s+(?:am\s+i\s+(?:in|playing)|is\s+(?:active|focused|open|running))|which\s+(?:window|game)\s+is\s+(?:active|open|running)|(?:do\s+you\s+)?know\s+what\s+(?:game\s+)?(?:i'm|i\s+am|im)\s+playing)\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:what\s+does\s+this\s+(?:error|exception|warning|traceback)\s+mean|explain\s+this\s+(?:error|bug|traceback)|how\s+(?:do\s+i\s+|to\s+)?fix\s+this\s+(?:error|bug|issue))\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:explain\s+what\s+this\s+(?:script|file|code|module|function)\s+does|what\s+does\s+this\s+(?:script|file|code|module|function)\s+do|summarize\s+this\s+(?:script|code))\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:summarize\s+(?:what(?:'s|\s+is)\s+on\s+)?this\s+(?:page|article|tab|website|site|window)|what(?:'s|\s+is)\s+this\s+(?:page|article|tab)\s+about)\b",
                    q_lower,
                )
                or re.search(
                    r"\b(?:write\s+a\s+reply|draft\s+a\s+reply|reply\s+to\s+this\s+(?:thread|post|email|message|comment)|help\s+me\s+reply\s+to\s+this)\b",
                    q_lower,
                )
            )
        )
        if active_window_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("active_window", client_scope=client_scope)
            win_res = self.window_engine.handle_contextual_query(
                prompt=prompt,
                clipboard_agent=self.clipboard_agent,
                model_mgr=self.model_mgr,
                llm_callback=self if not dry_run else None,
                dry_run=dry_run,
            )
            win_info = win_res.get("window_info", {})
            if win_info.get("app_label"):
                self.last_context["app"] = win_info["app_label"]
            if win_info.get("active_file_path") or win_info.get("active_file"):
                self.last_context["file"] = win_info.get("active_file_path") or win_info.get("active_file")

            plan_res = {
                "action": "active_window",
                "sub_action": win_res.get("sub_action", "status"),
                "args": {"query": cleaned_query, "app": win_info.get("app_label")},
                "window_info": win_info,
                "draft": win_res.get("draft"),
                "status": win_res.get("status", "success"),
                "voice_response": normalize_for_tts(win_res.get("voice_response", "Checked active window.")),
            }
            if not dry_run:
                self.session_state["last_action"] = "active_window"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.10 CLIPBOARD COPILOT & CODE DEBUGGER
        # -------------------------------------------------------------
        clipboard_save_match = re.search(r"\bsave\s+(?:my\s+)?clipboard\s+(?:to\s+(?:a\s+)?note(?:\s+called)?|as\s+(?:a\s+)?note(?:\s+called)?|as|to\s+note)\s+['\"]?(.+?)['\"]?[\.\?!]*$", q_lower)
        if clipboard_save_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("clipboard_save", client_scope=client_scope)
            note_title = clipboard_save_match.group(1).strip().strip("'\"").rstrip(".?!")
            plan_res = {"action": "clipboard_save", "args": {"title": note_title}, "title": note_title}
            if not dry_run:
                save_res = self.clipboard_agent.save_clipboard_note(title=note_title, memory=self.memory, dry_run=False)
                plan_res["voice_response"] = normalize_for_tts(save_res.get("voice_response", f"Saved note {note_title}."))
                self.session_state["last_action"] = "clipboard_save"
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                save_res = self.clipboard_agent.save_clipboard_note(title=note_title, dry_run=True)
                plan_res["voice_response"] = save_res.get("voice_response", f"Prepared note {note_title}.")
            return plan_res

        clipboard_assist_match = (
            "clipboard" in q_lower
            or re.search(r"\b(?:copy|copied)\s+(?:this|that|it|everything)?\s*(?:to|into)\s+(?:the\s+|my\s+)?clipboard\b", q_lower)
            or re.search(r"\b(?:explain|diagnose|analyze|summarize|read|check)\s+(?:what\s+i\s+(?:just\s+)?copied|the\s+(?:code|file|script|error))\b", q_lower)
            or re.search(r"^(?:please\s+)?(?:explain|analyze|summarize|view|inspect|read|check)\s+(?:this\s+|the\s+|my\s+)?(?:file|code|script|traceback|error)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:view\s+or\s+analyze\s+(?:the\s+|this\s+)?file|analyze\s+this\s+file|explain\s+this\s+file|what\s+does\s+this\s+file\s+do)\b", q_lower)
        )
        if clipboard_assist_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("clipboard_assist", client_scope=client_scope)
            is_summary = bool(re.search(r"\b(?:summarize|brief\s+summary|overview)\b", q_lower))
            is_explain = bool(re.search(r"\b(?:explain|debug|diagnose|fix\s+the\s+error|solve|troubleshoot|review\s+code)\b", q_lower))
            is_read = not (is_summary or is_explain)

            if is_read:
                payload = self.clipboard_agent.resolve_clipboard_payload()
                kind = payload.get("kind", "empty")
                if kind == "empty":
                    voice_msg = "Your clipboard is currently empty."
                elif kind == "text":
                    raw_txt = (payload.get("text") or "").strip()
                    preview = raw_txt[:120].replace("\n", " ").strip()
                    suffix = "..." if len(raw_txt) > 120 else ""
                    voice_msg = f"Your clipboard contains: {preview}{suffix}"
                elif kind == "file":
                    fname = payload.get("source", "a file")
                    voice_msg = f"Your clipboard contains the file {fname}."
                else:
                    fname = payload.get("source", "a file")
                    voice_msg = f"Your clipboard contains the empty file {fname}."

                plan_res = {
                    "action": "clipboard_assist",
                    "sub_action": "clipboard_read",
                    "args": {"query": cleaned_query},
                    "clipboard_kind": kind,
                    "clipboard_text": payload.get("text", ""),
                    "voice_response": voice_msg
                }
                if not dry_run:
                    self.session_state["last_action"] = "clipboard_assist"
                    self._record_turn(prompt, voice_msg)
                return plan_res

            plan_res = {
                "action": "clipboard_assist",
                "args": {"query": cleaned_query},
                "sub_action": "clipboard_summarize" if is_summary else "clipboard_explain"
            }
            # Fallback file targeting: if clipboard is empty, check attached file or active window file
            target_text = None
            if self.attached_file_path and os.path.isfile(self.attached_file_path):
                try:
                    with open(self.attached_file_path, "r", encoding="utf-8", errors="ignore") as af:
                        target_text = f"[Attached File: {os.path.basename(self.attached_file_path)}]\n" + af.read(3000)
                except Exception:
                    pass
            elif not self.clipboard_agent.get_clipboard_text() and not self.clipboard_agent.get_clipboard_files():
                win_snap = self.window_engine.get_active_window_info(dry_run=dry_run)
                act_fp = win_snap.get("active_file_path")
                if act_fp and os.path.isfile(act_fp):
                    try:
                        with open(act_fp, "r", encoding="utf-8", errors="ignore") as wf:
                            target_text = f"[Active File: {os.path.basename(act_fp)}]\n" + wf.read(3000)
                    except Exception:
                        pass

            if not dry_run:
                if is_summary:
                    res = self.clipboard_agent.summarize_clipboard(llm=self, dry_run=False)
                else:
                    res = self.clipboard_agent.explain_clipboard(llm_callback=self, text=target_text, dry_run=False)
                plan_res["voice_response"] = normalize_for_tts(res.get("voice_response", "Clipboard processed."))
                self.session_state["last_action"] = "clipboard_assist"
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                if is_summary:
                    res = self.clipboard_agent.summarize_clipboard(dry_run=True)
                else:
                    res = self.clipboard_agent.explain_clipboard(text=target_text, dry_run=True)
                plan_res["voice_response"] = res.get("voice_response", "Clipboard assistant prepared.")
            return plan_res

        # -------------------------------------------------------------
        # 8.10 MULTI-LAYER VIRUS & SECURITY SCANNER
        # -------------------------------------------------------------
        # Allow commas, conversational repetitions, and clauses in security scan queries
        q_norm_scan = re.sub(r"[,;]+", " ", q_lower).strip()
        virus_scan_match = (
            re.search(r"\b(?:scan|check)\s+(?:my\s+)?([a-zA-Z0-9_\-\\\/\.\s]+?)\s+(?:for\s+viruses|for\s+malware|for\s+threats)[\.\?!]*$", q_norm_scan)
            or re.search(r"\b(?:virus\s+scan|malware\s+scan|security\s+scan|security\s+test)\s+(?:on\s+|for\s+)?(?:my\s+)?(.+?)[\.\?!]*$", q_norm_scan)
            or re.search(r"\b(?:scan|run\s+(?:a\s+)?(?:security|virus|malware)\s+(?:scan|test))\s+(?:on\s+|for\s+)?(.+?)[\.\?!]*$", q_norm_scan)
            or re.search(r"\b(?:check\s+if|is)\s+(?:my\s+)?([a-zA-Z0-9_\-\\\/\.\s]+?)\s+(?:is\s+)?(?:safe|clean|malware|a\s+virus)[\.\?!]*$", q_norm_scan)
            or re.search(r"\b(?:scan\s+my\s+downloads\s+folder|scan\s+downloads\s+folder|scan\s+my\s+downloads|scan\s+downloads)\b", q_norm_scan)
        )
        if virus_scan_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("virus_scan", client_scope=client_scope)
            raw_target = None
            if virus_scan_match.groups() and virus_scan_match.group(1):
                raw_target = virus_scan_match.group(1).strip()
            if not raw_target or "download" in q_lower:
                raw_target = "Downloads"
            # Strip redundant repeated scan prefixes like "the security scan for" or "the security virus scan for"
            raw_target = re.sub(r"^(?:the\s+)?(?:(?:security|virus|malware)\s*)+\s*(?:scan|test)\s+(?:on|for)\s+", "", raw_target, flags=re.IGNORECASE).strip()
            clean_scan_target = re.sub(r"^(?:on\s+|for\s+|in\s+)?", "", raw_target).strip()
            clean_scan_target = re.sub(r"^(?:my\s+)?(?:folder\s+called\s+|folder\s+named\s+|folder\s+|file\s+called\s+|file\s+named\s+|file\s+)?", "", clean_scan_target).strip().rstrip(".?!")

            # Cross-Module Pronoun Chaining: resolve "that specific folder", "that folder", "this folder", "the folder", "it"
            t_low = clean_scan_target.lower()
            if any(t_low == p or t_low.startswith(p) for p in [
                "that specific folder", "that folder", "this folder", "the folder", "that directory", "this directory",
                "that specific file", "that file", "this file", "the file", "that", "this", "it"
            ]) or t_low in ["folder", "directory", "file"]:
                clean_scan_target = (
                    self.last_context.get("folder")
                    or self.last_context.get("file")
                    or self.session_state.get("last_folder_path")
                    or self.session_state.get("last_folder_name")
                    or self.file_mgr.last_folder_path
                    or self.file_mgr.last_folder_name
                    or "Downloads"
                )
            elif "libra" in t_low and "test" in t_low:
                candidate = os.path.join(os.path.expanduser("~"), "Desktop", "libratest")
                if os.path.exists(candidate):
                    clean_scan_target = candidate
            elif "test file" in t_low or ("test" in t_low and ("c" in t_low or "txt" in t_low or "file" in t_low)):
                tester_path = os.path.join(os.path.expanduser("~"), "Desktop", "tester", "test.txt")
                if os.path.exists(tester_path):
                    clean_scan_target = tester_path

            scan_res = self.security_scanner.scan_path(clean_scan_target, dry_run=dry_run)
            plan_res = {
                "action": "virus_scan",
                "args": {"target": clean_scan_target},
                "target": clean_scan_target,
                "status": scan_res.get("status"),
                "file_name": scan_res.get("file_name"),
                "sha256": scan_res.get("sha256"),
                "defender_status": scan_res.get("defender_status"),
                "issues": scan_res.get("issues", []),
                "voice_response": scan_res.get("voice_response")
            }
            if not dry_run:
                self.session_state["last_action"] = "virus_scan"
                self._record_turn(prompt, plan_res["voice_response"])
            return plan_res

        # -------------------------------------------------------------
        # 8.11 LOCAL DOCUMENT RAG ("Chat with Your Files")
        # -------------------------------------------------------------
        doc_rag_match = (
            re.search(r"^(?:please\s+)?(?:read|analyze|inspect|examine|summarize)\s+(?:my\s+)?(?:the\s+)?(?:file\s+|document\s+|pdf\s+)?([a-zA-Z0-9_\-\s]+?\.(?:pdf|docx|txt|py|md|json|log|csv))(?:(?:\s+and\s+answer|\s+and\s+tell\s+me|\s+and\s+summarize)?(?:\s+(.+))?)?[\.\?!]*$", q_lower)
            or re.search(r"\b(?:search\s+in|ask)\s+(?:my\s+)?([a-zA-Z0-9_\-\s]+?\.(?:pdf|docx|txt|py|md|json|log|csv))\s+(?:for|about)?\s*(.+)[\.\?!]*$", q_lower)
            or re.search(r"^(?:please\s+)?(?:read|analyze|summarize)\s+my\s+([a-zA-Z0-9_\-\s]+?)(?:\s+(?:pdf|proposal|document|resume|paper))(?:\s+(?:and\s+answer|about|for)\s+(.+))?[\.\?!]*$", q_lower)
            or re.search(r"\b(?:summarize|explain)\s+(?:the\s+)?(?:file|document|pdf)\s+([a-zA-Z0-9_\-\s\.]+?)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:read|explain|summarize|what\s+is\s+inside)\s+(?:the\s+|my\s+)?readme(?:\.md|\s+file)?\b", q_lower)
        )
        doc_file = None
        rag_question = None

        # 1. Attached file in session or GUI takes highest priority
        if self.attached_file_path:
            attached_keywords = [
                "file", "document", "doc", "pdf", "readme", "inside", "content", "contents",
                "explain", "summarize", "summary", "read", "say", "says", "about this",
                "what is this", "what does this", "what is it", "tell me", "what's in", "what is in",
                "this", "here", "it", "meaning"
            ]
            if any(k in q_lower for k in attached_keywords) or doc_rag_match:
                doc_file = self.attached_file_path
                rag_question = cleaned_query
                doc_rag_match = True

        # 2. Named file pattern without an attached file
        if doc_rag_match and not doc_file:
            if hasattr(doc_rag_match, "group") and doc_rag_match.groups() and doc_rag_match.group(1):
                doc_file = doc_rag_match.group(1).strip()
                rag_question = (doc_rag_match.group(2) if len(doc_rag_match.groups()) >= 2 and doc_rag_match.group(2) else "Summarize the key points of this document.").strip()
            elif "readme" in q_lower:
                doc_file = "README.md"
                rag_question = cleaned_query
            else:
                doc_file = self.attached_file_path if self.attached_file_path else "document"
                rag_question = cleaned_query

        if doc_rag_match:
            self.last_context["file"] = doc_file
            plan_res = {
                "action": "document_rag",
                "args": {"file": doc_file, "question": rag_question},
                "file": doc_file,
                "question": rag_question
            }
            active_email = self._get_turn_user_email()
            if not dry_run:
                rag_res = self.document_rag.query_document(
                    doc_file, rag_question, dry_run=False, llm=self,
                    client_scope=client_scope, user_email=active_email
                )
                plan_res["status"] = rag_res.get("status", "success")
                plan_res["voice_response"] = normalize_for_tts(rag_res.get("voice_response", f"Read {doc_file}."))
                plan_res["chunks"] = rag_res.get("chunks", [])
                plan_res["file_path"] = rag_res.get("file_path")
                self.session_state["last_action"] = "document_rag"
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                rag_res = self.document_rag.query_document(
                    doc_file, rag_question, dry_run=True,
                    client_scope=client_scope, user_email=active_email
                )
                plan_res["status"] = rag_res.get("status", "success")
                plan_res["voice_response"] = rag_res.get("voice_response", f"Ready to query {doc_file}.")
                plan_res["chunks"] = rag_res.get("chunks", [])
            return plan_res

        # -------------------------------------------------------------
        # 8.12 WORKSPACE MACROS & PROFILES
        # -------------------------------------------------------------
        workspace_match = (
            re.search(r"^(?:please\s+)?(?:start|activate|launch|switch\s+to|set\s+up|prepare\s+for|enter)\s+(coding|study|gaming)\s+(?:mode|workspace|profile)[\.\?!]*$", q_lower)
            or re.search(r"^(?:please\s+)?(?:start|activate|launch)\s+(?:the\s+)?(coding|gaming)\s+(?:workspace|mode)[\.\?!]*$", q_lower)
            or re.search(r"^(?:please\s+)?(?:exit|reset|leave)\s+(?:workspace|workspace\s+profile|workspace\s+mode)[\.\?!]*$", q_lower)
        )
        if workspace_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("launch_workspace", client_scope=client_scope)
            mode_name = workspace_match.group(1).strip() if workspace_match.groups() and workspace_match.group(1) else "reset"
            plan_res = {
                "action": "launch_workspace",
                "args": {"mode": mode_name},
                "mode": mode_name
            }
            res = self.briefing_and_workspaces.launch_workspace(mode_name, dry_run=dry_run)
            plan_res["voice_response"] = res.get("voice_response", f"Workspace {mode_name} activated.")
            if not dry_run:
                self.session_state["last_action"] = "launch_workspace"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.12.5 FULL SPOTIFY SEARCH, PLAYBACK & NOW-PLAYING INSPECTOR
        # -------------------------------------------------------------
        spotify_now_playing_match = re.search(
            r"\b(?:what\s+(?:song|track|music)\s+is\s+(?:playing|this)|what(?:'s|\s+is)\s+playing\s+on\s+spotify|who\s+sings\s+this\s+song|what\s+am\s+i\s+listening\s+to)\b",
            q_lower,
        )
        if spotify_now_playing_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("spotify_now_playing", client_scope=client_scope)
            np_res = self.spotify_agent.get_now_playing(dry_run=dry_run)
            plan_res = {
                "action": "spotify_now_playing",
                "args": {},
                "track": np_res.get("track"),
                "artist": np_res.get("artist"),
                "status": np_res.get("status"),
                "voice_response": np_res.get("voice_response"),
            }
            if not dry_run:
                self.session_state["last_action"] = "spotify_now_playing"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        spotify_play_match = (
            re.search(r"\b(?:play|listen\s+to|put\s+on|spin)\s+(.+?)\s+on\s+spotify[\.\?!]*$", q_lower)
            or re.search(r"\bon\s+spotify\s+(?:play|listen\s+to|put\s+on)\s+(.+)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:play|listen\s+to|put\s+on)(?:\s+some)?\s+music\s+on\s+spotify[\.\?!]*$", q_lower)
            or re.search(r"^(?:play|listen)\s+on\s+spotify[\.\?!]*$", q_lower)
        )
        if spotify_play_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("spotify_play", client_scope=client_scope)
            raw_match_query = ""
            if spotify_play_match.groups() and spotify_play_match.group(1):
                raw_match_query = spotify_play_match.group(1).strip()
            spotify_query = raw_match_query.rstrip(".?!")
            sp_res = self.spotify_agent.play_query(spotify_query, dry_run=dry_run)
            if sp_res.get("status") in ("api_unavailable", "auth_required") and self._is_generic_spotify_launch_request(prompt, spotify_query):
                return self._dispatch_safe_app_launch(
                    "spotify",
                    prompt=prompt,
                    route="llm.spotify_launch_fallback",
                    dry_run=dry_run,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )
            if sp_res.get("status") == "ambiguous":
                self.pending_connector_disambiguation = {
                    "tool_name": "spotify_control",
                    "connector": "spotify",
                    "spotify_action": "play",
                    "matches": sp_res.get("matches", []),
                }
            plan_res = {
                "action": "spotify_play",
                "args": {"query": spotify_query},
                "query": spotify_query,
                "status": sp_res.get("status"),
                "verified": sp_res.get("verified", False),
                "uri": sp_res.get("uri"),
                "device": sp_res.get("device"),
                "voice_response": sp_res.get("voice_response")
            }
            self.session_state["last_connector"] = "spotify"
            self.session_state["last_spotify_action"] = "play"
            if spotify_query:
                self.session_state["last_spotify_query"] = spotify_query
            if not dry_run:
                self.session_state["last_action"] = "spotify_play"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.13 ZERO-LATENCY HARDWARE MEDIA CONTROL
        # -------------------------------------------------------------
        media_match = (
            re.search(r"\b(?:pause\s+(?:the\s+)?(?:music|song|playback)|resume\s+(?:the\s+)?(?:music|song|playback)|play\s+(?:the\s+)?(?:music|song)|stop\s+(?:the\s+)?(?:music|song)|next\s+(?:track|song)|skip\s+(?:this\s+|the\s+)?(?:song|track|this)|previous\s+(?:track|song)|prev\s+track|volume\s+up|volume\s+down|louder|quieter|lower\s+(?:the\s+)?volume|turn\s+up\s+the\s+volume|turn\s+down\s+the\s+volume|mute\s+audio|mute\s+sound|unmute)\b", q_lower)
            or re.search(r"^(?:pause|resume|skip|next\s+song|previous\s+song|volume\s+up|volume\s+down|mute|unmute)[\.\?!]*$", q_lower)
        )
        if media_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("media_control", client_scope=client_scope)
            plan_res = {
                "action": "media_control",
                "args": {"command": q_lower}
            }
            media_res = self.media_ctrl.handle_command(q_lower, dry_run=dry_run)
            plan_res["vk_code"] = media_res.get("vk_code")
            plan_res["sub_action"] = media_res.get("action")
            plan_res["voice_response"] = media_res.get("voice_response", "Media command executed.")
            if not dry_run:
                self.session_state["last_action"] = "media_control"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.14 PROACTIVE DAILY BRIEFING
        # -------------------------------------------------------------
        briefing_match = (
            not self.has_realtime_signal(q_lower)
            and re.search(
                r"\b(?:morning\s+briefing|daily\s+briefing|boot\s+briefing|give\s+me\s+my\s+briefing|good\s+morning\s+libra|good\s+morning|status\s+report|what\s+is\s+my\s+briefing)\b",
                q_lower
            )
        )
        if briefing_match:
            if client_scope == "remote_web":
                return self._sandbox_blocked_response("daily_briefing", client_scope=client_scope)
            plan_res = {
                "action": "daily_briefing",
                "args": {}
            }
            brief_res = self.briefing_and_workspaces.generate_briefing(dry_run=dry_run)
            plan_res["voice_response"] = str(brief_res)
            plan_res["briefing"] = str(brief_res)
            plan_res["components"] = brief_res.get("components", {})
            if not dry_run:
                self.session_state["last_action"] = "daily_briefing"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.14.0 CROSS-MODULE SPATIAL DISTANCE & PRONOUN CHAINING (v9.0)
        # -------------------------------------------------------------
        dist_match = (
            re.search(r"\bhow\s+far\s+is\s+([a-zA-Z\s]+?)\s+from\s+(?:home|here|my\s+house|my\s+place|me)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:what\s+is\s+the\s+)?distance\s+(?:from\s+home\s+)?to\s+([a-zA-Z\s]+?)[\.\?!]*$", q_lower)
        )
        if dist_match:
            raw_target_city = dist_match.group(1).strip()
            if raw_target_city in ["it", "there", "that", "that city", "that place"]:
                target_city = self.last_context.get("city") or self.session_state.get("last_entity") or self.city
            else:
                target_city = raw_target_city
            geo = geocode_location(target_city)
            dist_km = self.spatial.distance_from_home(geo["latitude"], geo["longitude"])
            home_name = self.spatial.home_anchor.get("neighborhood", "Kuala Lumpur")
            spoken_dist = f"{geo['name']} is approximately {dist_km} kilometers away from your home in {home_name}."
            plan_res = {
                "action": "spatial_distance",
                "args": {"location": geo["name"], "distance_km": dist_km},
                "location": geo["name"],
                "distance_km": dist_km,
                "status": "success",
                "voice_response": spoken_dist,
            }
            if not dry_run:
                self.session_state["last_action"] = "spatial_distance"
                self._record_turn(prompt, spoken_dist)
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.14.1 DYNAMIC GLOBAL WEATHER ENGINE (STRICT ROUTE ISOLATION)
        # -------------------------------------------------------------
        from core.dispatcher import is_weather_intent, dispatch_weather
        weather_match = is_weather_intent(cleaned_query) or is_weather_intent(prompt)
        if weather_match:
            loc_extracted = None
            loc_m = re.search(
                r"\b(?:weather|forecast|temperature|rain|raining|hot|cold|warm)(?:\s+like|\s+is\s+it|\s+it\s+is)?\s+(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$",
                q_lower,
            )
            if not loc_m:
                loc_m = re.search(r"\b(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$", q_lower)
            if loc_m:
                raw_loc = loc_m.group(1).strip()
                raw_loc = re.sub(
                    r"\b(?:today|tomorrow|right\s+now|now|this\s+weekend|this\s+week|tonight|please|for\s+me)\b",
                    "",
                    raw_loc,
                    flags=re.IGNORECASE,
                ).strip(" ,.?!'")
                if raw_loc and raw_loc not in ["me", "here", "my area", "outside"]:
                    if raw_loc in ["there", "that city", "that place", "it"] and self.last_context.get("city"):
                        loc_extracted = self.last_context["city"]
                    else:
                        loc_extracted = raw_loc

            if not loc_extracted:
                if re.search(r"\b(?:there|that\s+place|that\s+city)\b", q_lower) and self.last_context.get("city"):
                    loc_extracted = self.last_context["city"]

            date_label = "today"
            if "tomorrow" in q_lower:
                date_label = "tomorrow"
            elif "weekend" in q_lower:
                date_label = "this weekend"

            w_res = get_weather(location_query=loc_extracted, dry_run=dry_run)
            loc_arg = (loc_extracted or w_res.get("location") or self.city).lower()
            self.last_context["city"] = w_res.get("location") or loc_extracted or self.city
            plan_res = {
                "action": "weather",
                "args": {"location": loc_arg, "date": date_label},
                "location": w_res.get("location"),
                "latitude": w_res.get("latitude"),
                "longitude": w_res.get("longitude"),
                "temperature_c": w_res.get("temperature_c"),
                "condition": w_res.get("condition"),
                "rain_chance": w_res.get("rain_chance"),
                "status": w_res.get("status", "success"),
                "voice_response": w_res.get("voice_response"),
            }
            if not dry_run:
                self.session_state["last_action"] = "weather"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.14.2 FREE UTILITY BELT: CURRENCY, MATH/UNIT, WORLD CLOCK, PING (v9.0)
        # -------------------------------------------------------------
        util_res = self.utility_belt.handle_query(cleaned_query, context=self.last_context, dry_run=dry_run)
        if util_res is not None:
            plan_res = {
                "action": "utility",
                "sub_action": util_res.get("sub_action", "utility"),
                "args": {k: v for k, v in util_res.items() if k != "voice_response"},
                **util_res,
            }
            if not dry_run:
                self.session_state["last_action"] = "utility"
                self._record_turn(prompt, plan_res.get("voice_response", ""))
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.15 HERMES SKILL FORGE: AUTONOMOUS SKILL CREATION
        # -------------------------------------------------------------
        skill_create_match = (
            re.search(r"^(?:please\s+|can\s+you\s+)?(?:create|learn|build|teach\s+yourself)\s+(?:a\s+)?(?:new\s+)?(?:skill\s*(?:called|named)?|how\s+to|to)\s*(.+)$", q_lower)
            or re.search(r"\bsave\s+(?:that\s+|this\s+)?workflow\s+as\s+(?:a\s+)?skill\s*(?:called|named)?\s*(.+)$", q_lower)
        )
        if skill_create_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("create_skill", client_scope=client_scope)
            raw_task = skill_create_match.group(1).strip().rstrip(".?!")
            res = self.skill_forge.create_skill(
                raw_task,
                llm_callback=self.call_ollama if not dry_run else None,
                dry_run=dry_run
            )
            plan_res = {
                "action": "create_skill",
                "args": {"task": raw_task},
                "slug": res.get("slug"),
                "name": res.get("name"),
                "status": res.get("status"),
                "voice_response": res.get("voice_response")
            }
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.16 HERMES SKILL FORGE: SKILL REGISTRY LISTING
        # -------------------------------------------------------------
        skill_list_match = re.search(
            r"\b(?:what\s+skills\s+do\s+you\s+have|list\s+(?:your\s+)?(?:learned\s+)?skills|show\s+(?:your\s+)?(?:learned\s+)?skills|list\s+skills)\b",
            q_lower
        )
        if skill_list_match:
            skills = self.skill_forge.list_skills()
            if skills:
                names = [s["name"] for s in skills]
                voice_msg = f"I have {len(skills)} learned skill{'s' if len(skills) > 1 else ''} in my forge: " + ", ".join(names) + "."
            else:
                voice_msg = "I do not have any custom skills in my forge yet. You can ask me to learn one anytime."
            plan_res = {
                "action": "list_skills",
                "args": {},
                "skills": skills,
                "voice_response": voice_msg
            }
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.17 PERSONA ENGINE: DYNAMIC SOUL TRAIT UPDATE
        # -------------------------------------------------------------
        personality_match = (
            re.search(r"^(?:please\s+)?(?:be\s+more|talk\s+more|sound\s+more|switch\s+to|set\s+tone\s+to)\s+(.+?)[\.\?!]*$", q_lower)
            or re.search(r"\b(?:update\s+your\s+soul|change\s+your\s+personality|change\s+your\s+tone)\b", q_lower)
        )
        if personality_match:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("update_personality", client_scope=client_scope)
            ack_msg = self.persona.update_soul_trait(cleaned_query)
            plan_res = {
                "action": "update_personality",
                "args": {"instruction": cleaned_query},
                "instruction": cleaned_query,
                "voice_response": ack_msg
            }
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.18 HERMES SKILL FORGE: DYNAMIC TRIGGER MATCHING
        # -------------------------------------------------------------
        matched_skill = self.skill_forge.match_skill(prompt)
        if matched_skill:
            if client_scope != "local_desktop":
                return self._sandbox_blocked_response("run_learned_skill", client_scope=client_scope)
            slug = matched_skill.get("slug")
            plan_res = {
                "action": "run_learned_skill",
                "args": {"skill_slug": slug, "prompt": prompt},
                "slug": slug,
                "name": matched_skill.get("name")
            }
            if not dry_run:
                run_res = self.skill_forge.run_skill(
                    slug,
                    args={"prompt": prompt},
                    context={"city": self.city},
                    llm_callback=self.call_ollama
                )
                plan_res["status"] = run_res.get("status")
                plan_res["result"] = run_res
                plan_res["voice_response"] = run_res.get("voice_response", f"Executed skill {matched_skill.get('name')}.")
            else:
                plan_res["status"] = "success"
                plan_res["voice_response"] = f"Learned skill '{matched_skill.get('name')}' ready to execute."
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.19 AUTONOMOUS DATA SCIENCE & VISUALIZATION PIPELINE (v7.0)
        # -------------------------------------------------------------
        ds_match = (
            re.search(r"\b(?:find\s+(?:me\s+)?(?:valid\s+)?data\s+(?:on|about|for)|analyze\s+(?:the\s+)?dataset|make\s+(?:it\s+into\s+)?a\s+visualization|generate\s+a\s+(?:plot|chart|visualization)|plot\s+(?:the\s+)?data|correlate)\b", q_lower)
            or (
                any(k in q_lower for k in ["data", "dataset", "statistics", "trend", "correlation", "csv"])
                and any(v in q_lower for v in ["visualization", "visualize", "plot", "chart", "graph", "explain", "analyze"])
            )
        )
        if ds_match:
            self.idle_daemon.record_user_activity()
            ds_res = self.data_scientist.run_analysis(
                cleaned_query,
                llm_callback=self.call_ollama if not dry_run else None,
                dry_run=dry_run
            )
            plan_res = {
                "action": "data_science",
                "args": {"query": cleaned_query},
                "query": cleaned_query,
                "status": ds_res.get("status", "success"),
                "plot_path": ds_res.get("plot_path"),
                "stats": ds_res.get("stats", {}),
                "hud_card": ds_res.get("hud_card"),
                "voice_response": ds_res.get("voice_response", "Data analysis and visualization completed.")
            }
            self.last_context["dataframe"] = "df"
            if not dry_run:
                self.session_state["last_action"] = "data_science"
                self._record_turn(prompt, plan_res["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 8.20 LAYER 2: SEMANTIC EXEMPLAR INTENT MATCHER (v9.0)
        # -------------------------------------------------------------
        sem_hit = self._semantic_intent_match(cleaned_query)
        if sem_hit is not None:
            s_intent = sem_hit.get("intent")
            s_slot = sem_hit.get("slot")
            if s_intent == "weather":
                w_res = get_weather(location_query=s_slot, dry_run=dry_run)
                loc_arg = (s_slot or w_res.get("location") or self.city).lower()
                self.last_context["city"] = w_res.get("location") or s_slot or self.city
                plan_res = {
                    "action": "weather",
                    "args": {"location": loc_arg, "date": "today"},
                    "location": w_res.get("location"),
                    "latitude": w_res.get("latitude"),
                    "longitude": w_res.get("longitude"),
                    "status": w_res.get("status", "success"),
                    "voice_response": w_res.get("voice_response"),
                }
                if not dry_run:
                    self.session_state["last_action"] = "weather"
                    self._record_turn(prompt, plan_res["voice_response"])
                return self._process_response(plan_res, prompt, dry_run=dry_run)
            elif s_intent == "open_app" and s_slot:
                if client_scope != "local_desktop":
                    return self._sandbox_blocked_response("open_app", client_scope=client_scope)
                return self._dispatch_safe_app_launch(
                    s_slot,
                    prompt=prompt,
                    route="llm.open_app_semantic_slang",
                    dry_run=dry_run,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )
            elif s_intent == "close_app" and s_slot:
                if client_scope != "local_desktop":
                    return self._sandbox_blocked_response("close_app", client_scope=client_scope)
                stt_close_block = self._check_stt_hallucination_guard(
                    prompt,
                    input_source=input_source,
                    stt_meta=stt_meta,
                    is_fuzzy=False,
                )
                if stt_close_block:
                    record_app_audit_event(
                        event="close_blocked",
                        outcome="blocked",
                        raw_trigger=prompt,
                        route="llm.close_app_semantic_slang",
                        requested_target=s_slot,
                        resolved_app=None,
                        match_type="stt_blocked",
                        fuzzy_score=0.0,
                        dry_run=dry_run,
                        detail=f"stt_hallucination_guard:{stt_close_block}",
                        audit_log_path=getattr(self.dispatcher, "audit_log_path", None),
                    )
                    return {
                        "action": "chat",
                        "status": "stt_guard_ignored",
                        "blocked_by_stt_guard": True,
                        "stt_guard_reason": stt_close_block,
                        "args": {},
                        "voice_response": "I didn't catch a clear close command—please repeat which app you want me to close.",
                    }
                plan_res = {
                    "action": "close_app",
                    "args": {"target": s_slot, "target_app": s_slot},
                    "target": s_slot,
                    "target_app": s_slot,
                }
                if not dry_run:
                    ok_c, msg = self.dispatcher.close_app(s_slot, dry_run=False, raw_trigger=prompt, route="llm.close_app_semantic_slang")
                    plan_res["status"] = (
                        "success"
                        if ok_c
                        else ("blocked" if "protected" in (msg or "").lower() else "not_found")
                    )
                    plan_res["voice_response"] = normalize_for_tts(msg)
                else:
                    ok_dry, dry_msg = self.dispatcher.close_app(s_slot, dry_run=True, raw_trigger=prompt, route="llm.close_app_semantic_slang")
                    plan_res["status"] = "dry_run" if ok_dry else "blocked"
                    plan_res["voice_response"] = dry_msg if not ok_dry else f"Terminated {s_slot}."
                return self._process_response(plan_res, prompt, dry_run=dry_run)

        # -------------------------------------------------------------
        # 9. OPEN-ENDED NATURAL QUERIES: OLLAMA JSON TOOL & INTENT ROUTER
        # -------------------------------------------------------------
        router_ctx_lines = []
        if self.session_state.get("last_action"):
            router_ctx_lines.append(f"Last action: {self.session_state.get('last_action')}")
        if self.session_state.get("last_connector"):
            router_ctx_lines.append(f"Last connector: {self.session_state.get('last_connector')}")
        if self.session_state.get("last_spotify_query"):
            router_ctx_lines.append(f"Last Spotify target: {self.session_state.get('last_spotify_query')}")
        if self.conversation_history:
            for turn in self.conversation_history[-4:]:
                role_lbl = "User" if turn.get("role") == "user" else "Libra"
                router_ctx_lines.append(f"{role_lbl}: {str(turn.get('content', ''))[:140]}")
        router_ctx_block = "\n".join(router_ctx_lines) if router_ctx_lines else "None"

        system_prompt = (
            "You are a precision intent & tool router for Project Libra. Classify the user query into ONE action:\n"
            "- 'chat': General conversation, greetings, hypothetical questions, capability questions (e.g. can you predict next month's weather), static textbook facts/science, philosophy, opinions, or jokes.\n"
            "- 'web_search': Queries requiring current/recent real-world info, current politicians/leaders, latest news/scores/benchmarks, or explicit web search requests.\n"
            "- 'spotify_play': ANY request to play, put on, switch to, or listen to a song/artist/album on Spotify — INCLUDING conversational follow-ups referencing a prior Spotify turn (e.g. 'try again with Don Toliver', 'now do Drake', 'I'm in the mood for The Weeknd', 'switch the vibe to Travis Scott'). Put ONLY the artist/track name in 'query'.\n"
            "- 'spotify_queue': Request to add/queue a song or artist to the Spotify queue. Put ONLY the artist/track name in 'query'.\n"
            "- 'spotify_pause': Request to pause or stop Spotify playback.\n"
            "- 'spotify_search': Request ONLY to search Spotify without playing. Put the search term in 'query'.\n"
            "- 'spotify_volume': Request to change Spotify volume. Include integer 'volume_percent' (0-100).\n\n"
            "CRITICAL RULE: If the user is asking to play/switch/queue/pause/search music on Spotify (even indirectly or as a follow-up), NEVER choose 'chat' — choose the matching 'spotify_*' action.\n"
            "Output ONLY a raw JSON object:\n"
            '{"action": "chat|web_search|spotify_play|spotify_queue|spotify_pause|spotify_search|spotify_volume", "query": "extracted artist/track or search query, else empty string", "volume_percent": null}'
        )

        chosen_action = "chat"
        search_query = cleaned_query
        router_volume: Optional[int] = None

        # Conversational Chitchat, Well-being, Persona, and Greetings Guard
        chitchat_patterns = [
            r"\b(?:how\s+(?:are\s+you|you\s+doing|you\s+feeling|do\s+you\s+feel|is\s+it\s+going|have\s+you\s+been|was\s+your\s+day))\b",
            r"\b(?:what(?:'s|\s+is)\s+up|what\s+are\s+you\s+doing|what\s+are\s+you\s+up\s+to|how(?:'s|\s+is)\s+your\s+day|how\s+do\s+you\s+do)\b",
            r"\b(?:are\s+you\s+(?:okay|ok|alive|awake|happy|ready|there|good|feeling\s+well))\b",
            r"\b(?:good\s+(?:morning|afternoon|evening|night|day))\b",
            r"^(?:hello|hi|hey|greetings|yo|sup|hiya|howdy)\b",
            r"\b(?:any\s+fun\s+stuff\s+(?:we\s+can\s+do|to\s+do)|what\s+should\s+we\s+do|bored|entertain\s+me)\b",
            r"\b(?:tell\s+me\s+a\s+joke|can\s+you\s+sing|who\s+are\s+you)\b",
        ]
        # Real-time intelligence fast-path: news, sports, current events, crypto (Checked FIRST)
        realtime_signals = [
            "breaking news", "headlines", "latest news", "top news", "news update",
            "nba", "nfl", "mlb", "nhl", "premier league", "champions league", "epl", "f1", "formula 1",
            "match score", "game score", "live score", "who won the game", "who won the match",
            "league standings", "playoff standings",
            "bitcoin price", "crypto price", "stock price", "price of bitcoin", "price of btc", "price of eth"
        ]

        temporal_news_signals = [
            r"\b(?:news|headlines?|updates?|scores?|results?|standings|schedule|events?|weather|stock|crypto)\s+(?:today|tonight|yesterday|this week|now)\b",
            r"\b(?:today|tonight|yesterday|this week)(?:'s)?\s+(?:news|headlines?|updates?|scores?|results?|standings|schedule|events?|weather|stock|crypto)\b",
            r"\bwhat\s+(?:happened|occurred)\s+(?:today|tonight|yesterday|this week)\b"
        ]
        has_realtime = self.has_realtime_signal(q_lower)

        # Only treat input as chitchat if it is short (<= 8 words) and has NO real-time signal
        word_count = len(cleaned_query.split())
        is_chitchat = (
            word_count <= 8
            and not has_realtime
            and any(re.search(pat, q_lower) for pat in chitchat_patterns)
        )

        if has_realtime:
            chosen_action = "web_search"
            search_query = cleaned_query
        elif is_chitchat:
            chosen_action = "chat"
        else:
            router_model = self.models.get("router", "qwen3:8b")
            chat_model = self.models.get("chat", "qwen3:8b")
            is_gaming = bool(getattr(self, "vram_governor", None) and self.vram_governor.is_gaming_lite_mode())
            router_keep_alive = "0s" if (is_gaming or router_model != chat_model) else "15m"
            router_user_prompt = f"Recent Context:\n{router_ctx_block}\n\nCurrent User Query: \"{cleaned_query}\""
            raw_json = self.call_ollama(
                model=router_model,
                prompt=router_user_prompt,
                system_prompt=system_prompt,
                as_json=True,
                timeout=20,
                include_history=False,
                keep_alive=router_keep_alive
            )

            parsed = extract_valid_json(raw_json)
            if parsed and "action" in parsed:
                chosen_action = str(parsed.get("action", "chat") or "chat").strip().lower()
                if parsed.get("query"):
                    search_query = str(parsed["query"]).strip()
                if parsed.get("volume_percent") is not None:
                    try:
                        router_volume = max(0, min(100, int(parsed["volume_percent"])))
                    except Exception:
                        router_volume = None
            else:
                # Fallback heuristic if Ollama failed or returned invalid JSON
                if not is_chitchat and any(k in q_lower for k in ["prime minister", "president", "latest news", "breaking news"]):
                    chosen_action = "web_search"
                else:
                    chosen_action = "chat"

        # Dispatch LLM-reasoned Spotify actions through the verified official API connector!
        if chosen_action in ("spotify_play", "spotify_queue", "spotify_pause", "spotify_search", "spotify_volume"):
            sp_sub = chosen_action.replace("spotify_", "")
            sp_args: Dict[str, Any] = {"action": sp_sub}
            if sp_sub in ("play", "queue", "search"):
                cleaned_target = self._clean_spotify_target(search_query)
                if cleaned_target:
                    sp_args["query"] = cleaned_target
                elif sp_sub in ("queue", "search"):
                    chosen_action = "chat"
            elif sp_sub == "volume":
                if router_volume is not None:
                    sp_args["volume_percent"] = router_volume
                else:
                    chosen_action = "chat"
            if chosen_action.startswith("spotify_"):
                sp_plan_res = self._execute_spotify_connector_action(
                    action=sp_sub,
                    args=sp_args,
                    prompt=prompt,
                    dry_run=dry_run,
                    client_scope=client_scope,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )
                return self._process_response(sp_plan_res, prompt, dry_run=dry_run)

        if chosen_action == "web_search":
            # Ensure key entities from the prompt remain preserved in query
            if "prime minister" in q_lower and "prime minister" not in search_query.lower():
                search_query = f"prime minister {search_query}"
            plan_res = {"action": "web_search", "args": {"query": search_query}, "query": search_query}
            if not dry_run:
                res_data = self.execute_research(search_query, prompt=prompt)
                plan_res["voice_response"] = res_data["voice_response"]
                plan_res["sources"] = res_data["sources"]
                self._record_turn(prompt, res_data["voice_response"])
            return self._process_response(plan_res, prompt, dry_run=dry_run)
        else:
            plan_res = {"action": "chat", "args": {}}
            if not dry_run:
                relevant_memories = self.memory.recall_relevant(prompt, limit=2, user_email=self._get_turn_user_email())
                relevant_episodes = self.memory.recall_episodes(prompt, limit=2)
                ctx_blocks = []
                # Phase 11: Ingest live active window and currently running game so chat never hallucinates stale games
                try:
                    live_win = self.window_engine.get_active_window_info(dry_run=False)
                    running_game = self.window_engine.detect_running_game(dry_run=False)
                    live_lines = ["[Live Desktop & Game State]"]
                    if running_game:
                        live_lines.append(f"- Currently Playing Game: {running_game.get('app_label')} ({running_game.get('process_name')})")
                    else:
                        live_lines.append("- Currently Playing Game: None")
                    if live_win and live_win.get("app_label"):
                        live_lines.append(f"- Foreground Application: {live_win.get('app_label')} ({live_win.get('window_title')})")
                    ctx_blocks.append("\n".join(live_lines))
                except Exception:
                    pass
                # Phase 1: Ingest verified semantic facts
                if hasattr(self.memory, "format_semantic_facts_prompt"):
                    sem_facts = self.memory.format_semantic_facts_prompt()
                    if sem_facts:
                        ctx_blocks.append(sem_facts)
                # Phase 1: Ingest Markovian State
                if hasattr(self.memory, "get_markov_state"):
                    m_state = self.memory.get_markov_state()
                    if m_state.get("rolling_summary") or m_state.get("active_goal"):
                        m_lines = ["[Markovian Context State]"]
                        if m_state.get("active_goal"):
                            m_lines.append(f"- Active Goal: {m_state['active_goal']}")
                        if m_state.get("rolling_summary"):
                            m_lines.append(f"- Summary of Preceding Dialog: {m_state['rolling_summary']}")
                        ctx_blocks.append("\n".join(m_lines))
                if relevant_memories:
                    ctx_blocks.append("Stored Facts:\n" + "\n".join([f"- {r['content']}" for r in relevant_memories]))
                if relevant_episodes:
                    ctx_blocks.append("Past Conversations:\n" + "\n".join([f"- User asked: '{e['user_text']}' -> Libra answered: '{e['assistant_text']}'" for e in relevant_episodes]))
                mem_ctx = "\n\n".join(ctx_blocks) if ctx_blocks else "No prior user context recorded."
                sys_inst = (
                    f"You are Libra, an elite autonomous cybernetic desktop assistant. Date: {datetime.now().strftime('%A, %B %d, %Y')}. Location: {self.city}.\n"
                    f"<user_context>\n{mem_ctx}\n</user_context>\n"
                    f"{self.persona.get_system_prompt_addon()}\n"
                    "Respond conversationally in 1-2 spoken sentences.\n"
                    "CRITICAL MEMORY & CONTEXT RULES:\n"
                    "- NEVER quote, parrot, or copy past assistant answers from <user_context>.\n"
                    "- DO NOT mention past locations, weather, UV index, or past topics unless the user is explicitly asking about them.\n"
                    "- If the user makes casual remarks, gaming chatter, or speaks in another language, respond directly, politely, and briefly in 1 sentence. Do NOT hallucinate past conversations.\n"
                    "ABSOLUTE RULE: NEVER tell the user to 'search online yourself', 'check a weather website', or 'I don't have real-time access'. You are equipped with live weather, web search, and desktop tools.\n"
                    "CRITICAL: NEVER claim you are playing, queueing, pausing, or searching Spotify, sending Discord/WhatsApp messages, creating/opening folders, or launching apps when you are in 'chat' mode. Only report actions when a tool actually executed them."
                )
                reply = self.call_ollama(
                    self.models.get("chat", "qwen3:8b"),
                    cleaned_query,
                    system_prompt=sys_inst,
                    timeout=30,
                    include_history=True
                )
                clean_reply = re.sub(r"\{.*?\}", "", reply, flags=re.DOTALL).strip() or reply

                # Layer 3A: Intercept hallucinated Spotify/tool claims in chat mode & actually run verified tool!
                halluc_intercept = self._intercept_hallucinated_tool_claim(
                    prompt=prompt,
                    llm_reply=clean_reply,
                    dry_run=False,
                    client_scope=client_scope,
                    input_source=input_source,
                    stt_meta=stt_meta,
                )
                if halluc_intercept is not None:
                    return self._process_response(halluc_intercept, prompt, dry_run=False)

                intercepted = self._intercept_lazy_refusal(prompt, clean_reply, dry_run=False)
                if intercepted is not None:
                    self._record_turn(prompt, intercepted.get("voice_response", ""))
                    return self._process_response(intercepted, prompt, dry_run=False)

                # Anti-hallucination & anti-echo deduplication guard
                last_asst_voice = self.session_state.get("last_voice_response", "")
                lower_reply = clean_reply.lower()
                prompt_lower = prompt.lower()
                if (
                    (last_asst_voice and clean_reply.strip().lower() == last_asst_voice.strip().lower())
                    or ("kuantan" in lower_reply and "kuantan" not in prompt_lower)
                    or ("paku teh" in lower_reply and "paku teh" not in prompt_lower)
                    or ("uv" in lower_reply and "uv" not in prompt_lower)
                    or ("no need to pretend" in lower_reply)
                ):
                    clean_reply = "Understood. Let me know if you need any assistance, or enjoy your game!"

                plan_res["voice_response"] = clean_reply or "Understood. How can I assist you?"
                self.session_state["last_voice_response"] = plan_res["voice_response"]
                self._record_turn(prompt, plan_res["voice_response"])
            else:
                plan_res["voice_response"] = "Dry-run response."
            return self._process_response(plan_res, prompt, dry_run=dry_run)

    def _intercept_hallucinated_tool_claim(
        self,
        prompt: str,
        llm_reply: str,
        dry_run: bool = False,
        client_scope: str = "local_desktop",
        input_source: str = "text",
        stt_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Defense-in-depth anti-hallucination guard for chat mode.
        If the chat LLM pretends it is playing/queueing/searching Spotify (e.g.
        'Got it—let me queue up "Don Toliver" on Spotify for you.') without a tool
        having actually executed, extract the target and run the verified Spotify API
        connector for real (or refuse to lie if blocked/unparseable).
        """
        if not llm_reply:
            return None
        r_low = llm_reply.lower()
        if "spotify" not in r_low:
            return None

        claim_patterns = [
            r"(?:let\s+me|i(?:'ll|\s+will|\s+am|'m)\s+(?:going\s+to\s+)?|now\s+)?(queue(?:\s+up)?|queuing|play(?:ing)?|put(?:ting)?\s+on|start(?:ing)?|launch(?:ing)?|search(?:ing)?(?:\s+for)?)\s+[\"'“”]?([^\"'“”\.\!\?\n]{1,80}?)[\"'“”]?\s+on\s+spotify",
            r"(?:playing|queuing|starting)\s+[\"'“”]?([^\"'“”\.\!\?\n]{1,80}?)[\"'“”]?\s+(?:via|with|through)\s+spotify",
        ]
        for idx, pat in enumerate(claim_patterns):
            m = re.search(pat, llm_reply, re.IGNORECASE)
            if m:
                verb = (m.group(1) if idx == 0 else "play").lower()
                raw_target = m.group(2) if idx == 0 else m.group(1)
                target = self._clean_spotify_target(raw_target)
                if target:
                    # User explicitly asked to queue vs play (note: chat LLMs often say "queue up" casually when user meant play)
                    sp_act = "queue" if ("queue" in prompt.lower()) else ("search" if "search" in verb and "play" not in prompt.lower() else "play")
                    return self._execute_spotify_connector_action(
                        action=sp_act,
                        args={"action": sp_act, "query": target},
                        prompt=prompt,
                        dry_run=dry_run,
                        client_scope=client_scope,
                        input_source=input_source,
                        stt_meta=stt_meta,
                    )
        return None

    def _semantic_intent_match(self, prompt: str) -> Optional[Dict[str, Any]]:
        """
        Layer 2 Semantic Exemplar Matcher (v9.0).
        Catches casual phrasing, slang, and indirect requests across tool domains
        when Layer 1 exact regexes do not trigger.
        """
        q_low = (prompt or "").lower().strip()
        if not q_low:
            return None

        # Exclude hypothetical capability questions or static textbook questions
        if re.search(r"\b(?:can\s+you\s+predict|predict\s+the\s+weather|next\s+month|next\s+year|speed\s+of\s+light)\b", q_low):
            return None

        # 1. Casual Weather Exemplars ("yo could you check how hot it is in Kuantan", "do I need an umbrella in Penang")
        weather_signals = ["umbrella", "humid", "thunderstorm", "pouring", "sunny", "chilly", "degrees outside"]
        if any(ws in q_low for ws in weather_signals) or (
            any(w in q_low for w in ["weather", "rain", "hot", "cold", "forecast", "temperature"])
            and any(prep in q_low for prep in [" in ", " for ", " at ", " outside", " today", " right now"])
        ):
            loc_slot = None
            loc_m = re.search(r"\b(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$", q_low)
            if loc_m:
                raw_loc = re.sub(
                    r"\b(?:today|tomorrow|right\s+now|now|this\s+weekend|this\s+week|tonight|please|for\s+me)\b",
                    "",
                    loc_m.group(1).strip(),
                    flags=re.IGNORECASE,
                ).strip(" ,.?!'")
                if raw_loc and raw_loc not in ["me", "here", "my area", "outside"]:
                    loc_slot = raw_loc
            return {"intent": "weather", "slot": loc_slot, "score": 0.88}

        # 2. Casual App Close Exemplars — checked BEFORE launch slang ("shut off Discord", "nuke Notepad", "force quit Roblox")
        close_slang = re.search(
            r"\b(?:shut\s+off|nuke|force\s+quit|quit\s+out\s+of|end\s+task\s+on)\s+([a-zA-Z0-9_\-\s]+?)[\.\?!]*$",
            q_low,
        )
        if close_slang:
            app_slot = close_slang.group(1).strip()
            if app_slot and app_slot not in {"you", "me", "him", "her", "them", "us", "it"}:
                return {"intent": "close_app", "slot": app_slot, "score": 0.89}

        # 3. Casual App Launch Exemplars — strictly anchored & blocked on close/negation ("fire up Roblox", "boot up Valorant")
        stripped_cmd = re.sub(
            r"^(?:(?:hey\s+libra|libra|please|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|go\s+ahead\s+and)[\s,]+)+",
            "",
            q_low,
        ).strip()
        if not self._is_close_or_negated_launch(q_low, stripped_cmd):
            launch_slang = re.search(
                r"^(?:please\s+)?(?:fire\s+up|boot\s+up|spin\s+up)\s+([a-zA-Z0-9_\-\s]+?)[\.\?!]*$",
                stripped_cmd,
            )
            if launch_slang:
                app_slot = launch_slang.group(1).strip()
                return {"intent": "open_app", "slot": app_slot, "score": 0.90}

        return None

    def _intercept_lazy_refusal(self, user_prompt: str, llm_reply: str, dry_run: bool = False) -> Optional[dict]:
        """
        Layer 3 Zero-Refusal Autonomous Interceptor (v9.0).
        Intercepts lazy LLM refusals ('search online yourself', 'check a weather website',
        'check a website yourself', 'I don't have real-time data', 'as an AI') and
        autonomously escalates to live Weather, App Launch, or HardenedResearchEngine tools.
        """
        if not llm_reply:
            return None

        reply_lower = llm_reply.lower()
        refusal_phrases = [
            "search online",
            "search it yourself",
            "check a weather",
            "check a website",
            "website yourself",
            "i don't have real-time",
            "i do not have real-time",
            "i cannot browse",
            "i can't browse",
            "i don't have access to live",
            "i do not have access to live",
            "visit a website",
            "look it up on",
            "check online yourself",
            "as an ai",
            "don't have access to external",
            "do not have access to external",
            "no access to external",
            "don't have real-time",
            "do not have real-time",
            "cannot access external",
            "no record of injuries",
            "don't have any recorded information",
            "no recorded information or context about",
            "as a language model",
            "my knowledge cutoff",
            "cutoff date",
            "as of my last update",
            "as of my knowledge",
            "october 2023",
            "for real-time updates",
            "check the official",
            "trusted sports news",
            "official nba website",
            "my training data",
        ]
        if not any(phrase in reply_lower for phrase in refusal_phrases):
            return None

        q_low = (user_prompt or "").lower()
        if any(w in q_low for w in ["weather", "rain", "temperature", "forecast", "hot", "cold", "humid"]):
            loc_extracted = None
            loc_m = re.search(r"\b(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$", q_low)
            if loc_m:
                raw_loc = re.sub(
                    r"\b(?:today|tomorrow|right\s+now|now|this\s+weekend|this\s+week|tonight|please|for\s+me)\b",
                    "",
                    loc_m.group(1).strip(),
                    flags=re.IGNORECASE,
                ).strip(" ,.?!'")
                if raw_loc and raw_loc not in ["me", "here", "my area", "outside"]:
                    loc_extracted = raw_loc

            w_res = get_weather(location_query=loc_extracted, dry_run=dry_run)
            loc_arg = (loc_extracted or w_res.get("location") or self.city).lower()
            self.last_context["city"] = w_res.get("location") or loc_extracted or self.city
            return {
                "action": "weather",
                "args": {"location": loc_arg},
                "location": w_res.get("location"),
                "latitude": w_res.get("latitude"),
                "longitude": w_res.get("longitude"),
                "status": w_res.get("status", "success"),
                "voice_response": w_res.get("voice_response"),
                "intercepted_refusal": True,
            }

        # Non-weather refusal -> escalate to live web research
        if dry_run:
            return {
                "action": "web_search",
                "args": {"query": user_prompt},
                "query": user_prompt,
                "status": "success",
                "voice_response": f"Live web research completed for: {user_prompt}.",
                "intercepted_refusal": True,
            }

        res_data = self.execute_research(user_prompt, prompt=user_prompt)
        return {
            "action": "web_search",
            "args": {"query": user_prompt},
            "query": user_prompt,
            "sources": res_data.get("sources", []),
            "voice_response": res_data.get("voice_response", f"Completed live lookup for {user_prompt}."),
            "intercepted_refusal": True,
        }

    def plan_and_respond(self, user_query: str) -> dict:
        return self.plan(user_query, dry_run=False)

    def _execute_entity_lookup(self, entity: str, user_query: str, today_str: str) -> dict:
        print(f"[Knowledge Engine] Querying entity: '{entity}' for query: '{user_query}'")

        # Strip relational tokens to locate base Wikipedia article
        clean_target = entity
        for noise in [" wife", " husband", " net worth", " career", " salary", " age", " kids", " height"]:
            clean_target = clean_target.replace(noise, "")
        clean_target = clean_target.strip()

        summary = get_entity_summary(clean_target) if clean_target else ""

        # Check if query requests relational or fast-moving facts
        search_intel = ""
        needs_search = any(w in user_query.lower() for w in ["wife", "husband", "married", "net worth", "contract", "salary", "team currently", "currently"])

        if not summary or needs_search:
            print(f"[Knowledge Engine] Querying live web search for: '{entity}'")
            search_query = f"{clean_target} {user_query}" if clean_target else entity
            search_intel = search_live_web(search_query)

        combined_facts = f"Wikipedia Context:\n{summary}\n\nLive Search Intel:\n{search_intel}".strip()

        if not combined_facts or combined_facts == "Wikipedia Context:\n\nLive Search Intel:":
            return {"action": "chat", "voice_response": f"I couldn't locate verified records for {entity}."}

        synth_prompt = (
            f"You are Libra. Today is {today_str}.\n"
            f"User Question: '{user_query}'\n"
            f"Available Intel:\n{combined_facts}\n\n"
            f"Provide a direct, conversational 1 to 2 sentence answer addressing the user's specific question.\n"
            f"Do not mention 'according to Wikipedia' or 'search results'. No asterisks or bullet points."
        )
        voice_text = self.call_ollama(self.models.get("chat", "qwen3:8b"), synth_prompt, timeout=35)
        return {"action": "lookup_entity", "voice_response": voice_text or summary[:200]}

    def _record_turn(self, user_text: str, assistant_text: str):
        """Maintains the sliding window conversation history (max 6 turns) with Markovian compression and logs episodic memory."""
        if user_text:
            self.conversation_history.append({"role": "user", "content": user_text})
        if assistant_text:
            self.conversation_history.append({"role": "assistant", "content": assistant_text})
        # Phase 1: Markovian Sliding Window Compression (strictly <= 6 turns)
        if len(self.conversation_history) > 6:
            turns_to_fold = self.conversation_history[:-6]
            self.conversation_history = self.conversation_history[-6:]
            if hasattr(self.memory, "fold_conversation_into_markov"):
                try:
                    active_goal = self.session_state.get("active_goal", "")
                    recent_tools = []
                    last_act = self.session_state.get("last_action")
                    if last_act and last_act != "chat":
                        recent_tools.append({"action": last_act, "target": self.session_state.get("last_target")})
                    self.memory.fold_conversation_into_markov(
                        turns_to_fold,
                        current_goal=active_goal,
                        tool_outcomes=recent_tools
                    )
                except Exception as e:
                    print(f"[Markovian Fold Warning]: {e}")

        # Log episode into SemanticMemory
        if user_text and assistant_text:
            try:
                route = self.session_state.get("last_action") or "chat"
                self.memory.log_episode(user_text, assistant_text, route=route)
            except Exception as e:
                print(f"[Episodic Log Warning]: {e}")

            # Phase 10: Multi-Session Message Logging & Token Telemetry
            try:
                sid = getattr(self, "active_session_id", "default") or "default"
                tm = getattr(self, "last_token_metrics", None)
                route = self.session_state.get("last_action") or "chat"
                self.memory.add_session_message(
                    session_id=sid,
                    role="user",
                    content=user_text
                )
                self.memory.add_session_message(
                    session_id=sid,
                    role="assistant",
                    content=assistant_text,
                    token_metrics=tm,
                    tool_used=route
                )
            except Exception as e:
                pass