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
import threading
from typing import Any, Callable, Dict, List, Optional

import requests
from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from core.remote_task_client import ExecutionTarget, OffloadJobRecord, RemoteTaskClient
from tools.remote_gui_control import (
    RemoteGUIControlAgent,
    build_novnc_url,
    get_remote_executor_status_copy,
    is_remote_token_configured,
    load_remote_executor_config,
    save_remote_executor_config,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RemoteNodeController(QObject):
    """Thread-safe PyQt6 controller bridging Ubuntu Live UI with RemoteTaskClient & RemoteGUIControlAgent."""

    status_updated = pyqtSignal(dict)
    frame_received = pyqtSignal(bytes)
    action_recorded = pyqtSignal(dict)
    jobs_updated = pyqtSignal(list)
    config_saved = pyqtSignal(dict)
    browser_launched = pyqtSignal(dict)
    test_connection_finished = pyqtSignal(dict)

    def __init__(
        self,
        *,
        project_root: Optional[str] = None,
        llm_provider: Optional[Callable[[], Any]] = None,
        on_reload_callback: Optional[Callable[[], Any]] = None,
        task_client: Optional[RemoteTaskClient] = None,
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

        self.task_client = task_client or RemoteTaskClient(
            project_root=project_root,
            on_job_update=self._on_client_job_update,
        )
        if self.task_client.on_job_update is None:
            self.task_client.on_job_update = self._on_client_job_update

        self._agent: Optional[RemoteGUIControlAgent] = None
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

    def attach_llm_provider(self, llm_provider: Callable[[], Any]) -> None:
        self._llm_provider = llm_provider
        llm = llm_provider()
        gui = getattr(llm, "gui_control", None) if llm is not None else None
        if gui is not None and getattr(gui, "is_remote", False) and hasattr(gui, "set_on_action_callback"):
            gui.set_on_action_callback(self.record_action)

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
                params={"fmt": "jpeg", "quality": quality, "max_width": max_width},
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
        return {
            "ok": True,
            "healthy": True,
            "message": f"Connected to {merged.get('label') or 'Ubuntu Executor'} at {host}:{merged.get('port', 8790)}.",
            "health": health,
            "capabilities": caps if caps.get("ok") else {},
            "system": sys_info if sys_info.get("ok") else {},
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

    def launch_chrome(self, url: Optional[str] = None, *, async_call: bool = False) -> Optional[Dict[str, Any]]:
        def _exec() -> Dict[str, Any]:
            agent = self._get_agent()
            try:
                res = agent.launch_remote_browser(url=url)
            except Exception as exc:
                res = {"status": "error", "error": str(exc)}
            ok = str(res.get("status", "")).lower() in ("success", "ok", "started", "already_running") or bool(res.get("ok"))
            self.record_action({
                "timestamp": _utc_now_iso(),
                "action": "launch_browser",
                "detail": res.get("message") or res.get("error") or f"Requested Chrome launch ({url or 'default page'}).",
                "ok": ok,
            })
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

    def cancel_job(self, job_id: str) -> Optional[OffloadJobRecord]:
        return self.task_client.cancel_task(job_id)
