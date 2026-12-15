"""
Project Libra — Owner-Only Ubuntu Execution Node Controller (F12)

Drives the Main PC Desktop GUI's exclusive Ubuntu Live workspace:
  - Background polling of `/health`, `/capabilities`, `/system` via RemoteTaskClient
  - Throttled native JPEG snapshot stream (`/screenshot`) that automatically pauses
    whenever the Ubuntu Live view is hidden or when live noVNC mode is active
  - Guided setup persistence (`save_remote_executor_config`) + live `LocalLLM.reload_remote_executor`
  - Real-time Action Feed observer (`on_action_callback`)
  - Offload Job Queue ledger (`OffloadJobRecord`) ready for Main PC -> Ubuntu AI task offloading
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import inspect
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

import requests
from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from core.remote_task_client import ExecutionTarget, JobStatus, OffloadJobRecord, RemoteTaskClient
from tools.remote_gui_control import (
    RemoteGUIControlAgent,
    build_novnc_url,
    check_node_routes,
    format_outdated_executor_message,
    get_remote_executor_status_copy,
    is_remote_token_configured,
    load_remote_executor_config,
    save_remote_executor_config,
)
from tools.ubuntu_skill_memory import UbuntuSkillMemory


logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_POINTER_FEED_ACTIONS = frozenset({
    "click",
    "double_click",
    "right_click",
    "hover",
    "move",
    "drag",
    "click_mark",
})


def format_step_feed_detail(step_rec: Dict[str, Any]) -> str:
    """Formats a step record for the Ubuntu Live activity feed with grounded pointer coordinates."""
    if not isinstance(step_rec, dict):
        return ""
    act = str(step_rec.get("action") or "step").strip().lower()
    if act not in _POINTER_FEED_ACTIONS:
        obs_err = str(step_rec.get("observe_error") or "").strip()
        if obs_err and act == "observe":
            return f"observe failed: {obs_err}"
        reason = str(step_rec.get("plan_failure_reason") or "").strip()
        if reason == "password_prompt_detected":
            return "Password prompt detected. Use Take Over to enter it yourself."
        text = str(step_rec.get("summary") or step_rec.get("thought") or "").strip()
        if act in ("type_text", "paste_text"):
            err_code = str(((step_rec.get("result") or {}) if isinstance(step_rec.get("result"), dict) else {}).get("error") or "")
            if err_code == "password_prompt_blocked":
                return "Password prompt detected. Use Take Over to enter it yourself."
            return f"{act} (content redacted)"
        if reason:
            if reason in text:
                return text
            return f"{act}: {reason}" + (f" ({text})" if text else "")
        if obs_err:
            return (f"{text} [observe_error: {obs_err}]" if text else f"observe_error: {obs_err}")
        return text or f"Step {step_rec.get('step')}"

    args = step_rec.get("args") if isinstance(step_rec.get("args"), dict) else {}
    coord_source = str(step_rec.get("coord_source") or "").strip()
    rx = step_rec.get("resolved_x")
    ry = step_rec.get("resolved_y")
    if rx is None:
        rx = args.get("x1") if act == "drag" else args.get("x")
    if ry is None:
        ry = args.get("y1") if act == "drag" else args.get("y")

    lbl = str(step_rec.get("target_label") or args.get("target_label") or "").strip()
    mark_id = step_rec.get("mark_id")
    if mark_id is None:
        mark_id = args.get("mark_id")

    if coord_source == "unresolved":
        base = f"{act} blocked: pointer action without coordinates"
    elif coord_source == "at_current" or (bool(args.get("at_current")) and (rx is None or ry is None)):
        base = f"{act} at current position (at_current=true)"
    elif rx is not None and ry is not None:
        if mark_id is not None:
            base = (
                f"{act} ({rx},{ry}) on '{lbl}' via mark {mark_id}"
                if lbl
                else f"{act} ({rx},{ry}) via mark {mark_id}"
            )
        else:
            src = coord_source or "coords"
            base = (
                f"{act} ({rx},{ry}) on '{lbl}' via {src}"
                if lbl
                else f"{act} ({rx},{ry}) via {src}"
            )
    else:
        base = str(step_rec.get("thought") or step_rec.get("summary") or f"Step {step_rec.get('step')}")

    if step_rec.get("pointer_mismatch"):
        base += " [pointer_mismatch]"
    elif step_rec.get("verification") == "no_change":
        base += " (no screen change)"
    return base


class RemoteNodeController(QObject):
    """Thread-safe PyQt6 controller bridging Ubuntu Live UI with RemoteTaskClient, RemoteGUIControlAgent & UbuntuAutonomousAgent."""

    status_updated = pyqtSignal(dict)
    frame_received = pyqtSignal(bytes)
    action_recorded = pyqtSignal(dict)
    jobs_updated = pyqtSignal(list)
    job_step_updated = pyqtSignal(str, dict)
    approval_requested = pyqtSignal(dict)
    job_completed = pyqtSignal(dict)
    task_paused_changed = pyqtSignal(bool)
    config_saved = pyqtSignal(dict)
    browser_launched = pyqtSignal(dict)
    test_connection_finished = pyqtSignal(dict)
    skills_updated = pyqtSignal(list)
    train_mode_changed = pyqtSignal(bool)

    def __init__(
        self,
        *,
        project_root: Optional[str] = None,
        llm_provider: Optional[Callable[[], Any]] = None,
        on_reload_callback: Optional[Callable[[], Any]] = None,
        task_client: Optional[RemoteTaskClient] = None,
        autonomous_runner: Optional[Any] = None,
        skill_memory: Optional[Any] = None,
        train_mode: bool = False,
        snapshot_interval_ms: int = 1500,
        status_interval_ms: int = 12000,
        auto_poll: bool = False,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self.project_root = project_root
        self._llm_provider = llm_provider
        self._on_reload_callback = on_reload_callback
        self._lock = threading.RLock()
        self._actions: List[Dict[str, Any]] = []
        self._max_actions = 100
        self._last_status: Dict[str, Any] = {}

        self._active_view = False
        self._snapshot_mode = True
        self._status_inflight = False
        self._snapshot_inflight = False
        self._stopped = False
        self._train_mode = bool(train_mode)
        self._skill_memory = skill_memory
        self._skill_memory_injected = skill_memory is not None
        self._last_completed_outcome: Optional[Dict[str, Any]] = None
        self._outdated_warning_emitted: bool = False

        self.task_client = task_client or RemoteTaskClient(
            project_root=project_root,
            on_job_update=self._on_client_job_update,
        )
        if self.task_client.on_job_update is None:
            self.task_client.on_job_update = self._on_client_job_update

        self._agent: Optional[RemoteGUIControlAgent] = None
        self._runner: Optional[Any] = autonomous_runner
        self._runner_explicitly_set: bool = autonomous_runner is not None
        self._rebuild_agent_from_config()

        self.snapshot_timer = QTimer(self)
        self.snapshot_timer.setInterval(max(350, int(snapshot_interval_ms)))
        self.snapshot_timer.timeout.connect(self.request_snapshot)

        self.status_timer = QTimer(self)
        self.status_timer.setInterval(max(3000, int(status_interval_ms)))
        self.status_timer.timeout.connect(self.refresh_status)

        if auto_poll:
            self.status_timer.start()

    # ------------------------------------------------------------------
    # Config & Agent Lifecycle
    # ------------------------------------------------------------------

    def get_config(self) -> Dict[str, Any]:
        cfg = load_remote_executor_config(project_root=self.project_root)
        cfg["token_configured"] = is_remote_token_configured(cfg.get("token"))
        return cfg

    def is_configured(self) -> bool:
        cfg = self.get_config()
        return bool(cfg.get("enabled") and cfg.get("host") and is_remote_token_configured(cfg.get("token")))

    def get_novnc_url(self, *, view_only: bool = False) -> str:
        return build_novnc_url(self.get_config(), view_only=view_only)

    def _rebuild_agent_from_config(self) -> RemoteGUIControlAgent:
        cfg = self.get_config()
        agent = RemoteGUIControlAgent(config=cfg, on_action_callback=self.record_action)
        with self._lock:
            self._agent = agent
        return agent

    def _get_agent(self) -> RemoteGUIControlAgent:
        llm = self._llm_provider() if callable(self._llm_provider) else None
        llm_gui = getattr(llm, "gui_control", None) if llm is not None else None
        if llm_gui is not None and getattr(llm_gui, "is_remote", False):
            if hasattr(llm_gui, "set_on_action_callback"):
                llm_gui.set_on_action_callback(self.record_action)
            return llm_gui
        with self._lock:
            if self._agent is None:
                self._agent = RemoteGUIControlAgent(config=self.get_config(), on_action_callback=self.record_action)
            return self._agent

    def get_skill_memory(self) -> UbuntuSkillMemory:
        with self._lock:
            if self._skill_memory is not None:
                return self._skill_memory
        llm = self._llm_provider() if callable(self._llm_provider) else None
        llm_sk = getattr(llm, "ubuntu_skill_memory", None) if llm is not None else None
        if llm_sk is not None:
            with self._lock:
                self._skill_memory = llm_sk
            return llm_sk
        mem = getattr(llm, "memory", None) if llm is not None else None
        sk = UbuntuSkillMemory(memory=mem)
        with self._lock:
            self._skill_memory = sk
        return sk

    def attach_llm_provider(self, llm_provider: Callable[[], Any]) -> None:
        self._llm_provider = llm_provider
        llm = llm_provider() if callable(llm_provider) else None
        gui = getattr(llm, "gui_control", None) if llm is not None else None
        if gui is not None and getattr(gui, "is_remote", False) and hasattr(gui, "set_on_action_callback"):
            gui.set_on_action_callback(self.record_action)
        spatial = getattr(llm, "spatial", None) if llm is not None else None
        model_mgr = (getattr(llm, "model_mgr", None) or getattr(llm, "model_manager", None)) if llm is not None else None
        mem = getattr(llm, "memory", None) if llm is not None else None
        llm_existing_sk = getattr(llm, "ubuntu_skill_memory", None) if llm is not None else None
        if llm_existing_sk is not None and not self._skill_memory_injected:
            with self._lock:
                self._skill_memory = llm_existing_sk
            sk_mem = llm_existing_sk
        else:
            sk_mem = self.get_skill_memory()
            if llm is not None and hasattr(llm, "set_ubuntu_skill_memory"):
                try:
                    llm.set_ubuntu_skill_memory(sk_mem)
                except Exception:
                    pass
        if spatial is not None and gui is not None and getattr(gui, "is_remote", False):
            if hasattr(spatial, "set_remote_frame_provider") and hasattr(gui, "capture_screenshot"):
                try:
                    spatial.set_remote_frame_provider(gui.capture_screenshot)
                except Exception:
                    pass
        if self._runner is not None:
            if getattr(self._runner, "gui", None) is None:
                self._runner.gui = self._get_agent()
            if getattr(self._runner, "spatial", None) is None and spatial is not None:
                self._runner.spatial = spatial
            if getattr(self._runner, "model_mgr", None) is None and model_mgr is not None:
                self._runner.model_mgr = model_mgr
            if getattr(self._runner, "memory", None) is None and mem is not None:
                self._runner.memory = mem
            if getattr(self._runner, "skill_memory", None) is None:
                self._runner.skill_memory = sk_mem
            if getattr(self._runner, "connector_registry", None) is None and llm is not None:
                self._runner.connector_registry = getattr(llm, "connector_registry", None)

    # ------------------------------------------------------------------
    # Visibility-Aware Snapshot & Status Polling
    # ------------------------------------------------------------------

    def set_active_view(self, active: bool) -> None:
        """Pauses snapshot & periodic status polling when the Ubuntu Live tab is hidden."""
        self._active_view = bool(active)
        self._sync_timers()
        if self._active_view and not self._stopped:
            self.refresh_status()
            if self._snapshot_mode and self.is_configured():
                self.request_snapshot()

    def set_snapshot_mode(self, enabled: bool) -> None:
        """Enables or disables throttled HTTP JPEG snapshot polling (disabled in noVNC mode)."""
        self._snapshot_mode = bool(enabled)
        self._sync_timers()
        if self._active_view and self._snapshot_mode and self.is_configured() and not self._stopped:
            self.request_snapshot()

    def is_snapshot_polling_active(self) -> bool:
        return bool(self.snapshot_timer.isActive())

    def _sync_timers(self) -> None:
        if self._stopped or not self._active_view:
            if self.snapshot_timer.isActive():
                self.snapshot_timer.stop()
            if self.status_timer.isActive():
                self.status_timer.stop()
            return

        if not self.status_timer.isActive():
            self.status_timer.start()

        if self._snapshot_mode and self.is_configured():
            if not self.snapshot_timer.isActive():
                self.snapshot_timer.start()
        else:
            if self.snapshot_timer.isActive():
                self.snapshot_timer.stop()

    def stop(self) -> None:
        self._stopped = True
        self._active_view = False
        if self.snapshot_timer.isActive():
            self.snapshot_timer.stop()
        if self.status_timer.isActive():
            self.status_timer.stop()

    # ------------------------------------------------------------------
    # Health, Capabilities, System & Snapshot Fetch
    # ------------------------------------------------------------------

    def poll_status_sync(self, *, timeout: float = 2.5) -> Dict[str, Any]:
        """Synchronously probes `/health`, `/capabilities`, and `/system` with sanitized errors."""
        cfg = self.get_config()
        self.task_client.refresh_config(config=cfg, project_root=self.project_root)

        configured = bool(cfg.get("enabled") and cfg.get("host") and is_remote_token_configured(cfg.get("token")))
        summary: Dict[str, Any] = {
            "enabled": bool(cfg.get("enabled")),
            "configured": configured,
            "online": False,
            "label": cfg.get("label") or "Ubuntu Executor",
            "host": cfg.get("host") or "",
            "port": int(cfg.get("port", 8790)),
            "novnc_port": int(cfg.get("novnc_port", 6080)),
            "cdp_port": int(cfg.get("cdp_port", 9222)),
            "scheme": cfg.get("scheme") or "http",
            "token_configured": is_remote_token_configured(cfg.get("token")),
            "novnc_url": build_novnc_url(cfg, view_only=False) if cfg.get("host") else "",
            "novnc_view_only_url": build_novnc_url(cfg, view_only=True) if cfg.get("host") else "",
            "status_copy": get_remote_executor_status_copy(cfg),
            "health": {},
            "capabilities": {},
            "system": {},
            "version": {},
            "outdated": False,
            "missing_routes": [],
            "version_warning": "",
            "error": "",
            "checked_at": _utc_now_iso(),
        }

        if not configured:
            with self._lock:
                self._last_status = copy.deepcopy(summary)
            return summary

        health = self.task_client.fetch_health(timeout=timeout)
        summary["health"] = health
        if health.get("ok"):
            summary["online"] = True
            summary["status_copy"] = f"Connected to {summary['label']} ({summary['host']})."
            caps = self.task_client.fetch_capabilities(timeout=timeout)
            sys_info = self.task_client.fetch_system_info(timeout=timeout)
            if caps.get("ok"):
                summary["capabilities"] = caps
            if sys_info.get("ok"):
                summary["system"] = sys_info

            ver: Dict[str, Any] = {}
            if hasattr(self.task_client, "fetch_version"):
                ver = self.task_client.fetch_version(timeout=timeout)
            if (not ver or (not ver.get("outdated") and not ver.get("routes"))) and isinstance(health.get("routes"), list):
                missing_from_health = check_node_routes(health.get("routes"))
                if missing_from_health:
                    ver = {
                        "ok": False,
                        "outdated": True,
                        "missing_routes": missing_from_health,
                        "routes": list(health.get("routes") or []),
                        "message": format_outdated_executor_message(missing_from_health),
                    }
            summary["version"] = ver
            if ver.get("outdated"):
                warn_msg = str(
                    ver.get("message")
                    or format_outdated_executor_message(ver.get("missing_routes"))
                )
                summary["outdated"] = True
                summary["missing_routes"] = list(ver.get("missing_routes") or [])
                summary["version_warning"] = warn_msg
                summary["status_copy"] = warn_msg
                if not self._outdated_warning_emitted:
                    self._outdated_warning_emitted = True
                    self.record_action({
                        "timestamp": _utc_now_iso(),
                        "action": "executor_version",
                        "detail": warn_msg,
                        "ok": False,
                        "outdated": True,
                        "missing_routes": list(summary["missing_routes"]),
                        "version_warning": warn_msg,
                    })
            else:
                self._outdated_warning_emitted = False
        else:
            summary["online"] = False
            err = str(health.get("error") or "Could not reach Ubuntu node.")
            summary["error"] = err
            summary["status_copy"] = f"{summary['label']} is currently offline or unreachable."

        with self._lock:
            self._last_status = copy.deepcopy(summary)
        return summary

    def get_last_status(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._last_status)

    def refresh_status(self) -> None:
        if self._stopped or self._status_inflight:
            return
        self._status_inflight = True

        def _worker():
            try:
                res = self.poll_status_sync()
                if not self._stopped:
                    self.status_updated.emit(res)
            finally:
                self._status_inflight = False

        threading.Thread(target=_worker, daemon=True, name="UbuntuStatusPoll").start()

    def fetch_snapshot_bytes_sync(self, *, quality: int = 75, max_width: int = 1280, timeout: float = 3.5) -> Optional[bytes]:
        """Fetches a live JPEG snapshot frame from the configured Ubuntu executor."""
        cfg = self.get_config()
        if not (cfg.get("enabled") and cfg.get("host") and is_remote_token_configured(cfg.get("token"))):
            return None
        scheme = cfg.get("scheme") or "http"
        base_url = f"{scheme}://{cfg['host']}:{int(cfg.get('port', 8790))}"
        token = str(cfg.get("token") or "").strip()
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Executor-Token": token,
        }
        try:
            resp = requests.get(
                f"{base_url}/screenshot",
                params={"fmt": "jpeg", "quality": quality, "max_width": max_width, "cursor": "1"},
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception:
            return None
        return None

    def request_snapshot(self) -> None:
        if self._stopped or not self._active_view or not self._snapshot_mode or self._snapshot_inflight:
            return
        self._snapshot_inflight = True

        def _worker():
            try:
                raw = self.fetch_snapshot_bytes_sync()
                if raw and not self._stopped:
                    self.frame_received.emit(raw)
            finally:
                self._snapshot_inflight = False

        threading.Thread(target=_worker, daemon=True, name="UbuntuSnapshotPoll").start()

    # ------------------------------------------------------------------
    # Guided Setup: Test Connection & Atomic Save + Hot-Reload
    # ------------------------------------------------------------------

    def test_connection_sync(self, candidate_cfg: Dict[str, Any], *, timeout: float = 3.0) -> Dict[str, Any]:
        """Tests candidate connection details without mutating saved configuration."""
        merged = self.get_config()
        if isinstance(candidate_cfg, dict):
            for k, v in candidate_cfg.items():
                if k == "token" and (not v or set(str(v).strip()) <= {"*", "•"}):
                    continue
                merged[k] = v
        merged["enabled"] = True

        host = str(merged.get("host") or "").strip()
        token = str(merged.get("token") or "").strip()
        if not host:
            return {"ok": False, "healthy": False, "error": "Enter your Ubuntu Tailscale IP or hostname first."}
        if not is_remote_token_configured(token):
            return {"ok": False, "healthy": False, "error": "Enter your Ubuntu executor access token (at least 8 characters)."}

        probe_client = RemoteTaskClient(config=merged)
        health = probe_client.fetch_health(timeout=timeout)
        if not health.get("ok"):
            return {
                "ok": False,
                "healthy": False,
                "error": health.get("error") or "Unable to reach the Ubuntu node.",
                "health": health,
            }
        caps = probe_client.fetch_capabilities(timeout=timeout)
        sys_info = probe_client.fetch_system_info(timeout=timeout)
        ver = probe_client.fetch_version(timeout=timeout)
        outdated = bool(ver.get("outdated"))
        version_warning = str(ver.get("message") or "") if outdated else ""
        msg = f"Connected to {merged.get('label') or 'Ubuntu Executor'} at {host}:{merged.get('port', 8790)}."
        if outdated and version_warning:
            msg = f"{msg} Warning: {version_warning}"
        return {
            "ok": True,
            "healthy": True,
            "message": msg,
            "health": health,
            "capabilities": caps if caps.get("ok") else {},
            "system": sys_info if sys_info.get("ok") else {},
            "version": ver,
            "outdated": outdated,
            "missing_routes": list(ver.get("missing_routes") or []),
            "version_warning": version_warning,
        }

    def test_connection_async(self, candidate_cfg: Dict[str, Any]) -> None:
        cfg_copy = copy.deepcopy(candidate_cfg)

        def _worker():
            res = self.test_connection_sync(cfg_copy)
            if not self._stopped:
                self.test_connection_finished.emit(res)

        threading.Thread(target=_worker, daemon=True, name="UbuntuTestConn").start()

    def save_and_reload(
        self,
        cfg: Dict[str, Any],
        *,
        store_token_in_keyring: bool = False,
        clear_token: bool = False,
    ) -> Dict[str, Any]:
        """
        Atomically saves remote executor settings to `config.local.json["remote_executor"]`,
        preserves unrelated auth secrets, and hot-reloads `LocalLLM.reload_remote_executor`.
        """
        if not isinstance(cfg, dict):
            return {"ok": False, "error": "Invalid Ubuntu node configuration payload."}

        # Validate host & ports strictly before persisting
        for pkey in ("port", "novnc_port", "cdp_port"):
            if pkey in cfg and cfg[pkey] is not None:
                try:
                    pval = int(cfg[pkey])
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"Invalid {pkey}: must be an integer between 1 and 65535."}
                if not (1 <= pval <= 65535):
                    return {"ok": False, "error": f"Invalid {pkey}: {pval} must be between 1 and 65535."}

        host_val = str(cfg.get("host") if "host" in cfg else self.get_config().get("host") or "").strip()
        if host_val and any(ch in host_val for ch in (" ", "\n", "\r", "/", "\\", ";")):
            return {"ok": False, "error": "Invalid Ubuntu host address."}
        if bool(cfg.get("enabled", False)) and not host_val:
            return {"ok": False, "error": "Enter your Ubuntu Tailscale IP or hostname before enabling."}

        saved = save_remote_executor_config(
            cfg,
            store_token_in_keyring=store_token_in_keyring,
            clear_token=clear_token,
            project_root=self.project_root,
        )
        self.task_client.refresh_config(config=saved, project_root=self.project_root)
        self._outdated_warning_emitted = False
        self._rebuild_agent_from_config()

        reload_info: Dict[str, Any] = {}
        llm = self._llm_provider() if callable(self._llm_provider) else None
        if llm is not None and hasattr(llm, "reload_remote_executor"):
            try:
                reload_info = llm.reload_remote_executor(
                    on_action_callback=self.record_action,
                    project_root=self.project_root,
                )
            except Exception as exc:
                reload_info = {"error": str(exc)}

        if self._runner is not None:
            self._runner.gui = self._get_agent()

        if callable(self._on_reload_callback):
            try:
                self._on_reload_callback()
            except Exception as exc:
                reload_info["callback_error"] = str(exc)

        result = {
            "ok": True,
            "config": {k: v for k, v in saved.items() if k != "token"},
            "token_configured": is_remote_token_configured(saved.get("token")),
            "token_in_keyring": bool(saved.get("token_in_keyring", False)),
            "reloaded": reload_info,
        }
        self.record_action({
            "timestamp": _utc_now_iso(),
            "action": "config_saved",
            "detail": f"Updated Ubuntu Executor settings ({saved.get('host') or 'unconfigured'}).",
            "ok": True,
        })
        self._sync_timers()
        if not self._stopped:
            self.config_saved.emit(result)
            self.refresh_status()
        return result

    test_connection = test_connection_sync
    save_and_enable = save_and_reload

    # ------------------------------------------------------------------
    # Remote Actions & Offload Job Queue
    # ------------------------------------------------------------------

    def _mark_outdated_from_runtime(
        self,
        warning: str,
        missing_routes: Optional[List[str]] = None,
    ) -> None:
        cfg = self.get_config()
        with self._lock:
            status = copy.deepcopy(self._last_status) if self._last_status else {
                "enabled": bool(cfg.get("enabled")),
                "configured": self.is_configured(),
                "label": cfg.get("label") or "Ubuntu Executor",
                "host": cfg.get("host") or "",
                "port": int(cfg.get("port", 8790)),
                "novnc_port": int(cfg.get("novnc_port", 6080)),
                "cdp_port": int(cfg.get("cdp_port", 9222)),
                "scheme": cfg.get("scheme") or "http",
                "token_configured": is_remote_token_configured(cfg.get("token")),
                "health": {},
                "capabilities": {},
                "system": {},
                "error": "",
            }
            status["online"] = True
            status["configured"] = True
            status["outdated"] = True
            if missing_routes is not None:
                status["missing_routes"] = list(missing_routes)
            status["version_warning"] = str(warning)
            status["status_copy"] = str(warning)
            self._last_status = copy.deepcopy(status)
        if not self._stopped:
            self.status_updated.emit(status)

    def launch_chrome(self, url: Optional[str] = None, *, async_call: bool = False) -> Optional[Dict[str, Any]]:
        def _exec() -> Dict[str, Any]:
            agent = self._get_agent()
            try:
                res = agent.launch_remote_browser(url=url)
            except Exception as exc:
                res = {"status": "error", "error": str(exc)}
            ok = str(res.get("status", "")).lower() in ("success", "ok", "started", "already_running") or bool(res.get("ok"))
            detail = res.get("message") or res.get("error") or f"Requested Chrome launch ({url or 'default page'})."
            is_outdated = bool(res.get("outdated")) or ("Ubuntu executor is outdated" in str(detail))
            self.record_action({
                "timestamp": _utc_now_iso(),
                "action": "launch_browser",
                "detail": detail,
                "ok": ok,
                "outdated": is_outdated,
                "missing_routes": res.get("missing_routes"),
                "version_warning": detail if is_outdated else None,
            })
            if is_outdated:
                self._mark_outdated_from_runtime(str(detail), res.get("missing_routes"))
            if not self._stopped:
                self.browser_launched.emit(res)
            return res

        if async_call:
            threading.Thread(target=_exec, daemon=True, name="UbuntuLaunchChrome").start()
            return None
        return _exec()

    def record_action(self, event: Dict[str, Any]) -> None:
        item = {
            "timestamp": str(event.get("timestamp") or _utc_now_iso()),
            "action": str(event.get("action") or "action"),
            "detail": str(event.get("detail") or ""),
            "ok": bool(event.get("ok", True)),
        }
        is_outdated = bool(event.get("outdated")) or ("Ubuntu executor is outdated" in item["detail"])
        if is_outdated and event.get("action") != "executor_version":
            warn_msg = str(event.get("version_warning") or item["detail"])
            self._mark_outdated_from_runtime(warn_msg, event.get("missing_routes"))
        with self._lock:
            self._actions.insert(0, item)
            if len(self._actions) > self._max_actions:
                self._actions = self._actions[: self._max_actions]
        if not self._stopped:
            self.action_recorded.emit(item)

    record_action_event = record_action

    def get_recent_actions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._actions)

    def _on_client_job_update(self, _record: OffloadJobRecord) -> None:
        if not self._stopped:
            self.jobs_updated.emit(self.list_jobs())

    def list_jobs(self) -> List[OffloadJobRecord]:
        return self.task_client.list_jobs()

    def add_offload_job(self, record: OffloadJobRecord) -> OffloadJobRecord:
        return self.task_client.add_job(record)

    def submit_offload_job(
        self,
        title: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        target: ExecutionTarget = ExecutionTarget.UBUNTU_REMOTE,
    ) -> None:
        def _worker():
            self.task_client.submit_task(title=title, payload=payload, target=target)

        threading.Thread(target=_worker, daemon=True, name="UbuntuOffloadSubmit").start()

    def cancel_job(self, job_id: Optional[str] = None) -> Optional[OffloadJobRecord]:
        jid = self._resolve_active_job_id(job_id)
        if not jid:
            return None
        if self._runner is not None and hasattr(self._runner, "cancel"):
            try:
                self._runner.cancel(jid)
            except Exception:
                pass
        rec = self.task_client.cancel_task(jid)
        if not self._stopped:
            self.task_paused_changed.emit(False)
        return rec

    # ------------------------------------------------------------------
    # Protocol v2: Autonomous Ubuntu Agent & Live Task Controls (F25)
    # ------------------------------------------------------------------

    def set_autonomous_runner(self, runner: Any) -> None:
        with self._lock:
            self._runner = runner
            self._runner_explicitly_set = runner is not None

    def get_autonomous_runner(self) -> Any:
        from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent

        llm = self._llm_provider() if callable(self._llm_provider) else None
        gui = self._get_agent()
        spatial = getattr(llm, "spatial", None) if llm is not None else None
        model_mgr = (getattr(llm, "model_mgr", None) or getattr(llm, "model_manager", None)) if llm is not None else None
        mem = getattr(llm, "memory", None) if llm is not None else None
        sk_mem = self.get_skill_memory()
        conn_reg = getattr(llm, "connector_registry", None) if llm is not None else None

        with self._lock:
            existing_runner = self._runner
            explicit_runner = bool(getattr(self, "_runner_explicitly_set", False))

        if existing_runner is not None and explicit_runner:
            if getattr(existing_runner, "gui", None) is None and gui is not None:
                existing_runner.gui = gui
            if getattr(existing_runner, "spatial", None) is None and spatial is not None:
                existing_runner.spatial = spatial
            if getattr(existing_runner, "model_mgr", None) is None and model_mgr is not None:
                existing_runner.model_mgr = model_mgr
            if getattr(existing_runner, "memory", None) is None and mem is not None:
                existing_runner.memory = mem
            if getattr(existing_runner, "skill_memory", None) is None and sk_mem is not None:
                existing_runner.skill_memory = sk_mem
            if getattr(existing_runner, "connector_registry", None) is None and conn_reg is not None:
                existing_runner.connector_registry = conn_reg
            return existing_runner

        eff_spatial = spatial or (getattr(existing_runner, "spatial", None) if existing_runner is not None else None)
        if eff_spatial is None:
            try:
                from core.spatial import SpatialGroundingEngine
                eff_spatial = SpatialGroundingEngine()
            except Exception as exc:
                logger.warning(f"[RemoteNodeController] Lazy SpatialGroundingEngine init failed: {exc}")
                eff_spatial = None

        eff_model_mgr = model_mgr or (getattr(existing_runner, "model_mgr", None) if existing_runner is not None else None)
        if eff_model_mgr is None:
            try:
                from core.model_manager import ModelManager
                eff_model_mgr = ModelManager()
            except Exception as exc:
                logger.warning(f"[RemoteNodeController] Lazy ModelManager init failed: {exc}")
                eff_model_mgr = None

        if eff_spatial is not None and gui is not None and getattr(gui, "is_remote", False):
            if hasattr(eff_spatial, "set_remote_frame_provider") and hasattr(gui, "capture_screenshot"):
                try:
                    eff_spatial.set_remote_frame_provider(gui.capture_screenshot)
                except Exception:
                    pass

        if existing_runner is not None:
            if getattr(existing_runner, "gui", None) is None and gui is not None:
                existing_runner.gui = gui
            if eff_spatial is not None:
                existing_runner.spatial = eff_spatial
            if eff_model_mgr is not None:
                existing_runner.model_mgr = eff_model_mgr
            if getattr(existing_runner, "memory", None) is None and mem is not None:
                existing_runner.memory = mem
            if getattr(existing_runner, "skill_memory", None) is None and sk_mem is not None:
                existing_runner.skill_memory = sk_mem
            if getattr(existing_runner, "connector_registry", None) is None and conn_reg is not None:
                existing_runner.connector_registry = conn_reg
            runner = existing_runner
        else:
            runner = UbuntuAutonomousAgent(
                gui_control=gui,
                spatial=eff_spatial,
                model_mgr=eff_model_mgr,
                memory=mem,
                skill_memory=sk_mem,
                train_mode=self._train_mode,
                task_client=self.task_client,
                connector_registry=conn_reg,
            )

        is_complete = (
            getattr(runner, "spatial", None) is not None
            and (
                getattr(runner, "model_mgr", None) is not None
                or getattr(runner, "planner_fn", None) is not None
            )
        )
        with self._lock:
            self._runner = runner if is_complete else None
        return runner

    # ------------------------------------------------------------------
    # Train Mode & Learned Ubuntu Skills (M6)
    # ------------------------------------------------------------------

    def set_train_mode(self, enabled: bool) -> bool:
        val = bool(enabled)
        self._train_mode = val
        if self._runner is not None and hasattr(self._runner, "set_train_mode"):
            try:
                self._runner.set_train_mode(val)
            except Exception:
                pass
        if not self._stopped:
            self.train_mode_changed.emit(val)
        return val

    def is_train_mode(self) -> bool:
        return bool(self._train_mode)

    def list_learned_skills(self, query: Optional[str] = None) -> List[Dict[str, Any]]:
        try:
            return self.get_skill_memory().list_skills(query=query)
        except Exception:
            return []

    def delete_learned_skill(self, slug_or_id: Any) -> Dict[str, Any]:
        try:
            res = self.get_skill_memory().delete_skill(slug_or_id)
            if res.get("deleted") and not self._stopped:
                self.skills_updated.emit(self.list_learned_skills())
            return res
        except Exception as exc:
            return {"deleted": False, "message": str(exc)}

    def run_learned_skill(
        self,
        slug_or_id: Any,
        *,
        async_call: bool = True,
        train_mode: Optional[bool] = None,
    ) -> Dict[str, Any]:
        sk_mem = self.get_skill_memory()
        sk = sk_mem.get_skill(slug_or_id)
        if sk is None:
            return {"status": "error", "error": f"Learned Ubuntu skill '{slug_or_id}' not found."}
        goal = str(sk.get("goal_pattern") or sk.get("title") or "").strip()
        if not goal:
            return {"status": "error", "error": "Skill has no goal pattern."}
        return self.submit_autonomous_task(
            goal,
            train_mode=train_mode,
            matched_skill=sk,
            async_call=async_call,
        )

    def save_last_run_as_skill(self, title: str = "") -> Dict[str, Any]:
        last = copy.deepcopy(self._last_completed_outcome)
        if last is None and self._runner is not None and hasattr(self._runner, "get_last_run_result"):
            try:
                last = self._runner.get_last_run_result()
            except Exception:
                last = None
        if not isinstance(last, dict):
            return {"status": "error", "error": "No completed Ubuntu run available to save yet."}
        raw_steps = last.get("steps") or []
        distilled = [
            s
            for s in raw_steps
            if isinstance(s, dict)
            and s.get("action") not in ("done", "wait", "needs_help")
            and s.get("status", "success") == "success"
            and s.get("verification") != "no_change"
        ]
        if not distilled:
            return {"status": "error", "error": "Last Ubuntu run had no verified GUI steps to save."}
        was_ok = str(last.get("status") or "").lower() == "completed"
        goal = str(last.get("goal") or title or "Ubuntu UI workflow").strip()
        saved = self.get_skill_memory().save_skill(
            goal=goal,
            steps=distilled,
            title=str(title or "").strip() or None,
            failure_lessons=list(last.get("failure_lessons") or []),
            source="train_mode" if last.get("train_mode") else "autonomous",
            success=was_ok,
            pinned=True,
        )
        if not self._stopped:
            self.skills_updated.emit(self.list_learned_skills())
        return {"status": "saved", "skill": saved}

    def _resolve_active_job_id(self, job_id: Optional[str] = None) -> Optional[str]:
        if job_id:
            return str(job_id)
        if self._runner is not None and hasattr(self._runner, "get_active_job_id"):
            jid = self._runner.get_active_job_id()
            if jid:
                return jid
        active = self.task_client.get_active_job()
        return active.id if active is not None else None

    def launch_app(
        self,
        app: str,
        *,
        url: Optional[str] = None,
        async_call: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Launches or focuses any installed app on the Ubuntu node."""
        def _exec() -> Dict[str, Any]:
            agent = self._get_agent()
            try:
                if hasattr(agent, "launch_app"):
                    res = agent.launch_app(app, url=url)
                elif app.lower() in ("chrome", "chromium", "browser"):
                    res = agent.launch_remote_browser(url=url)
                else:
                    res = {"status": "error", "error": "Remote agent does not support launch_app."}
            except Exception as exc:
                res = {"status": "error", "error": str(exc)}
            ok = str(res.get("status", "")).lower() in ("success", "ok", "started", "already_running")
            detail = res.get("message") or res.get("error") or f"Opened {app} on Ubuntu."
            is_outdated = bool(res.get("outdated")) or ("Ubuntu executor is outdated" in str(detail))
            self.record_action({
                "timestamp": _utc_now_iso(),
                "action": "launch_app",
                "detail": detail,
                "ok": ok,
                "outdated": is_outdated,
                "missing_routes": res.get("missing_routes"),
                "version_warning": detail if is_outdated else None,
            })
            if is_outdated:
                self._mark_outdated_from_runtime(str(detail), res.get("missing_routes"))
            return res

        if async_call:
            threading.Thread(target=_exec, daemon=True, name=f"UbuntuLaunch-{app}").start()
            return None
        return _exec()

    def submit_autonomous_task(
        self,
        goal: str,
        *,
        kind: str = "autonomous_gui",
        pause_after_step: bool = False,
        pre_approval_grant: Optional[Dict[str, Any]] = None,
        unattended: bool = False,
        train_mode: Optional[bool] = None,
        matched_skill: Optional[Dict[str, Any]] = None,
        source_session_id: str = "default",
        scheduled_task_id: Optional[str] = None,
        async_call: bool = True,
    ) -> Dict[str, Any]:
        """Creates an OffloadJobRecord and runs an arbitrary multi-step goal via UbuntuAutonomousAgent."""
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            return {"status": "error", "error": "Goal cannot be empty."}
        eff_train = self._train_mode if train_mode is None else bool(train_mode)

        runner = self.get_autonomous_runner()
        # Keep runner's gui_control synced to latest remote agent
        if hasattr(runner, "gui") and runner.gui is None:
            runner.gui = self._get_agent()

        has_spatial = getattr(runner, "spatial", None) is not None
        has_model_planner = (
            getattr(runner, "model_mgr", None) is not None
            and hasattr(runner.model_mgr, "plan_ubuntu_vision_step")
        )
        has_custom_planner = getattr(runner, "planner_fn", None) is not None
        use_llm = bool(getattr(runner, "use_llm_planner", True))
        messaging_fastpath = (
            (not use_llm)
            and bool(getattr(self, "_runner_explicitly_set", False))
            and hasattr(runner, "parse_messaging_goal")
            and runner.parse_messaging_goal(clean_goal) is not None
        )
        planner_ok = has_custom_planner or has_model_planner or messaging_fastpath
        spatial_ok = has_spatial or messaging_fastpath

        if not planner_ok or not spatial_ok:
            missing: List[str] = []
            if not planner_ok:
                missing.append("no_planner_configured")
            if not spatial_ok:
                missing.append("no_spatial_engine")
            primary_reason = missing[0]
            msg = f"Libra is still loading, try again in a few seconds ({', '.join(missing)})."
            logger.warning(f"[RemoteNodeController] Refusing Ubuntu task '{clean_goal}': {msg}")
            self.record_action({
                "timestamp": _utc_now_iso(),
                "action": "autonomous_task",
                "detail": msg,
                "ok": False,
                "reason": primary_reason,
            })
            return {"status": "error", "reason": primary_reason, "missing": missing, "error": msg}

        rec = self.task_client.create_job(
            title=clean_goal[:90],
            target=ExecutionTarget.UBUNTU_REMOTE,
            payload={"goal": clean_goal, "unattended": bool(unattended), "train_mode": eff_train},
            goal=clean_goal,
            kind=kind,
            pause_after_step=bool(pause_after_step),
            source_session_id=source_session_id,
            scheduled_task_id=scheduled_task_id,
        )
        # Register job on remote node best-effort so X-Libra-Job-Id pause gate knows this job_id
        if self.task_client.base_url:
            try:
                self.task_client._request_json(
                    "POST",
                    "/tasks/submit",
                    payload={
                        "job_id": rec.id,
                        "title": rec.title,
                        "goal": rec.goal,
                        "kind": rec.kind,
                        "payload": rec.payload,
                        "max_steps": rec.max_steps,
                        "pause_after_step": rec.pause_after_step,
                    },
                )
            except Exception:
                pass

        self.record_action({
            "timestamp": _utc_now_iso(),
            "action": "autonomous_task",
            "detail": f"Started Ubuntu task: {clean_goal}",
            "ok": True,
        })

        def _on_step(jid: str, step_rec: Dict[str, Any]) -> None:
            if not self._stopped:
                self.job_step_updated.emit(jid, step_rec)
                self.record_action({
                    "timestamp": step_rec.get("timestamp") or _utc_now_iso(),
                    "action": str(step_rec.get("action") or "step"),
                    "detail": format_step_feed_detail(step_rec),
                    "ok": step_rec.get("status") != "error",
                })
                st_now = runner.get_job_state(jid) if hasattr(runner, "get_job_state") else None
                if st_now:
                    is_paused = st_now.get("status") in (
                        JobStatus.PAUSED.value,
                        JobStatus.USER_TAKEOVER.value,
                        JobStatus.WAITING_APPROVAL.value,
                    )
                    self.task_paused_changed.emit(is_paused)

        def _on_approval(req: Dict[str, Any]) -> None:
            if not self._stopped:
                self.approval_requested.emit(req)
                self.task_paused_changed.emit(True)

        def _run_job() -> Dict[str, Any]:
            run_kwargs: Dict[str, Any] = {
                "max_steps": rec.max_steps,
                "pause_after_step": bool(pause_after_step),
                "pre_approval_grant": pre_approval_grant,
                "unattended": bool(unattended),
                "on_step_callback": _on_step,
                "on_approval_callback": _on_approval,
            }
            try:
                sig = inspect.signature(runner.run_goal)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "train_mode" in sig.parameters:
                    run_kwargs["train_mode"] = eff_train
                if matched_skill is not None and (has_var_kw or "matched_skill" in sig.parameters):
                    run_kwargs["matched_skill"] = matched_skill
            except Exception:
                pass
            outcome = runner.run_goal(rec.id, clean_goal, **run_kwargs)
            outcome_out = dict(outcome) if isinstance(outcome, dict) else {"job_id": rec.id, "status": "completed"}
            outcome_out.setdefault("job_id", rec.id)
            outcome_out.setdefault("goal", clean_goal)
            outcome_out.setdefault("train_mode", eff_train)
            outcome_out.setdefault("source_session_id", source_session_id)
            outcome_out.setdefault("scheduled_task_id", scheduled_task_id)
            with self._lock:
                self._last_completed_outcome = copy.deepcopy(outcome_out)
            if not self._stopped:
                self.task_paused_changed.emit(False)
                self.job_completed.emit(outcome_out)
                self.jobs_updated.emit(self.list_jobs())
                if outcome_out.get("learned_skill") is not None:
                    self.skills_updated.emit(self.list_learned_skills())
            return outcome_out

        if async_call:
            threading.Thread(target=_run_job, daemon=True, name=f"UbuntuAuto-{rec.id}").start()
            return {"job_id": rec.id, "status": JobStatus.RUNNING.value, "goal": clean_goal, "train_mode": eff_train}

        return _run_job()

    def pause_task(self, job_id: Optional[str] = None, *, after_current_step: bool = True) -> Dict[str, Any]:
        jid = self._resolve_active_job_id(job_id)
        if not jid:
            return {"status": "idle", "message": "No active Ubuntu task to pause."}
        if self._runner is not None and hasattr(self._runner, "pause"):
            res = self._runner.pause(jid, after_current_step=after_current_step)
        else:
            rec = self.task_client.pause_task(jid, after_current_step=after_current_step)
            res = {"status": rec.status if rec else "not_found", "job_id": jid, "pause_after_step": after_current_step}
        if not self._stopped and not after_current_step:
            self.task_paused_changed.emit(True)
        return res

    def resume_task(self, job_id: Optional[str] = None, *, instruction: Optional[str] = None) -> Dict[str, Any]:
        jid = self._resolve_active_job_id(job_id)
        if not jid:
            return {"status": "idle", "message": "No paused Ubuntu task to resume."}
        if self._runner is not None and hasattr(self._runner, "resume"):
            res = self._runner.resume(jid, instruction=instruction)
        else:
            rec = self.task_client.resume_task(jid, instruction=instruction)
            res = {"status": rec.status if rec else "not_found", "job_id": jid, "instruction": instruction}
        if not self._stopped:
            self.task_paused_changed.emit(False)
        return res

    def takeover_task(
        self,
        job_id: Optional[str] = None,
        *,
        active: bool = True,
        handoff_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        jid = self._resolve_active_job_id(job_id)
        if not jid:
            return {"status": "idle", "message": "No active Ubuntu task for takeover."}
        if self._runner is not None and hasattr(self._runner, "takeover"):
            res = self._runner.takeover(jid, active=active, handoff_note=handoff_note)
        else:
            rec = self.task_client.takeover_task(jid, active=active, handoff_note=handoff_note or "")
            res = {"status": rec.status if rec else "not_found", "job_id": jid, "active": active}
        if not self._stopped:
            self.task_paused_changed.emit(bool(active))
        return res

    def approve_task(self, job_id: str, approval_id: str, approved: bool) -> Dict[str, Any]:
        if self._runner is not None and hasattr(self._runner, "approve"):
            res = self._runner.approve(job_id, approval_id, approved)
        else:
            rec = self.task_client.approve_task(job_id, approval_id, approved)
            res = {"status": rec.status if rec else "not_found", "job_id": job_id, "approved": approved}
        if not self._stopped:
            self.task_paused_changed.emit(not approved)
        return res

    def emergency_stop(self) -> Dict[str, Any]:
        if self._runner is not None and hasattr(self._runner, "emergency_stop"):
            res = self._runner.emergency_stop()
        else:
            res = self.task_client.emergency_stop()
        if not self._stopped:
            self.task_paused_changed.emit(False)
            self.jobs_updated.emit(self.list_jobs())
        return res
