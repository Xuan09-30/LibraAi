"""
Project Libra — Remote AI Task Offload Client & Contract (F4)

Defines the structured execution-target enum, job lifecycle record (`OffloadJobRecord`),
and thread-safe `RemoteTaskClient` connecting the Main PC Desktop Workstation to the
dedicated Ubuntu Execution Node (`remote_node/executor_server.py`) for node capability
discovery, system vitals, job tracking, and upcoming Main PC -> Ubuntu AI task offloading.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Union

import requests

from core.version import get_client_build_header
from tools.remote_gui_control import (
    DEFAULT_REMOTE_EXECUTOR_CONFIG,
    REQUIRED_EXECUTOR_ROUTES,
    check_node_routes,
    format_outdated_build_message,
    format_outdated_executor_message,
    is_outdated_executor_build,
    is_remote_token_configured,
    load_remote_executor_config,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ExecutionTarget(str, Enum):
    """Supported execution environments for Project Libra tasks."""

    LOCAL = "local"
    UBUNTU_REMOTE = "ubuntu_remote"


class JobStatus(str, Enum):
    """Canonical lifecycle states for an offload job (Protocol v2)."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_APPROVAL = "waiting_approval"
    USER_TAKEOVER = "user_takeover"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL_STATUSES = frozenset({
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.CANCELLED.value,
})


def _coerce_target(target: Union[ExecutionTarget, str]) -> ExecutionTarget:
    if isinstance(target, ExecutionTarget):
        return target
    raw = str(target or "").strip().lower()
    if raw == ExecutionTarget.LOCAL.value:
        return ExecutionTarget.LOCAL
    return ExecutionTarget.UBUNTU_REMOTE


def _coerce_status(status: Union[JobStatus, str]) -> str:
    if isinstance(status, JobStatus):
        return status.value
    raw = str(status or "").strip().lower()
    valid = {s.value for s in JobStatus}
    return raw if raw in valid else JobStatus.QUEUED.value


@dataclass
class OffloadJobRecord:
    """
    Serializable record tracking a local or Ubuntu-offloaded AI task.
    Client for the Ubuntu AI Offload & Capability Contract (v2, backward-compatible).
    """

    id: str
    title: str
    target_node: str
    status: str = JobStatus.QUEUED.value
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    summary: str = ""
    result_artifacts: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""
    target: ExecutionTarget = ExecutionTarget.UBUNTU_REMOTE
    payload: Dict[str, Any] = field(default_factory=dict)
    # Additive Protocol v2 fields (defaulted for full backward compatibility)
    goal: str = ""
    kind: str = "autonomous_gui"
    steps: List[Dict[str, Any]] = field(default_factory=list)
    current_step: int = 0
    max_steps: int = 20
    pause_after_step: bool = False
    pending_approval: Optional[Dict[str, Any]] = None
    source_session_id: str = "default"
    scheduled_task_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "target_node": self.target_node,
            "status": self.status.value if isinstance(self.status, JobStatus) else str(self.status),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "summary": self.summary,
            "result_artifacts": copy.deepcopy(self.result_artifacts),
            "error": self.error,
            "target": self.target.value if isinstance(self.target, ExecutionTarget) else str(self.target),
            "payload": copy.deepcopy(self.payload),
            "goal": self.goal,
            "kind": self.kind,
            "steps": copy.deepcopy(self.steps),
            "current_step": int(self.current_step),
            "max_steps": int(self.max_steps),
            "pause_after_step": bool(self.pause_after_step),
            "pending_approval": copy.deepcopy(self.pending_approval),
            "source_session_id": self.source_session_id,
            "scheduled_task_id": self.scheduled_task_id,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OffloadJobRecord":
        if not isinstance(data, dict):
            raise ValueError("OffloadJobRecord.from_dict expects a dictionary.")
        now = _utc_now_iso()
        artifacts = data.get("result_artifacts")
        payload = data.get("payload")
        steps = data.get("steps")
        pending_app = data.get("pending_approval")
        return cls(
            id=str(data.get("id") or f"job_{uuid.uuid4().hex[:10]}"),
            title=str(data.get("title") or "Untitled Task"),
            target_node=str(data.get("target_node") or "Ubuntu Executor"),
            status=_coerce_status(data.get("status", JobStatus.QUEUED.value)),
            created_at=str(data.get("created_at") or now),
            updated_at=str(data.get("updated_at") or now),
            summary=str(data.get("summary") or ""),
            result_artifacts=copy.deepcopy(artifacts) if isinstance(artifacts, list) else [],
            error=str(data.get("error") or ""),
            target=_coerce_target(data.get("target", ExecutionTarget.UBUNTU_REMOTE)),
            payload=copy.deepcopy(payload) if isinstance(payload, dict) else {},
            goal=str(data.get("goal") or ""),
            kind=str(data.get("kind") or "autonomous_gui"),
            steps=copy.deepcopy(steps) if isinstance(steps, list) else [],
            current_step=int(data.get("current_step", 0) or 0),
            max_steps=int(data.get("max_steps", 20) or 20),
            pause_after_step=bool(data.get("pause_after_step", False)),
            pending_approval=copy.deepcopy(pending_app) if isinstance(pending_app, dict) else None,
            source_session_id=str(data.get("source_session_id") or "default"),
            scheduled_task_id=str(data["scheduled_task_id"]) if data.get("scheduled_task_id") is not None else None,
        )


class RemoteTaskClient:
    """
    Client & job ledger for communicating with Project Libra's remote Ubuntu execution
    node (`/health`, `/capabilities`, `/system`, `/tasks/*` Protocol v2 endpoints).
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        session: Optional[Any] = None,
        project_root: Optional[str] = None,
        max_jobs: int = 100,
        on_job_update: Optional[Callable[[OffloadJobRecord], None]] = None,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: Optional[float] = None,
        db_path: Optional[str] = None,
    ):
        self._project_root = project_root
        self._session = session or requests.Session()
        self._max_jobs = max(1, int(max_jobs))
        self.on_job_update = on_job_update
        self._db_path = db_path

        self._lock = threading.RLock()
        self._jobs: Dict[str, OffloadJobRecord] = {}
        self._job_order: List[str] = []
        self._remote_ids: Dict[str, str] = {}

        self.config: Dict[str, Any] = {}
        self.enabled: bool = False
        self.host: str = ""
        self.port: int = 8790
        self.scheme: str = "http"
        self._token: str = ""
        self.timeout_sec: float = 10.0
        self.label: str = "Ubuntu Executor"
        self.base_url: str = ""

        merged_cfg = dict(config) if isinstance(config, dict) else None
        if base_url or token is not None or timeout is not None:
            from urllib.parse import urlparse

            merged_cfg = dict(merged_cfg or DEFAULT_REMOTE_EXECUTOR_CONFIG)
            if base_url or token is not None:
                merged_cfg["enabled"] = True
            if base_url:
                parsed = urlparse(str(base_url).strip())
                if parsed.scheme in ("http", "https"):
                    merged_cfg["scheme"] = parsed.scheme
                if parsed.hostname:
                    merged_cfg["host"] = parsed.hostname
                if parsed.port:
                    merged_cfg["port"] = parsed.port
            if token is not None:
                merged_cfg["token"] = str(token).strip()
            if timeout is not None:
                merged_cfg["timeout_sec"] = float(timeout)

        self.refresh_config(config=merged_cfg, project_root=project_root)
        if base_url:
            self.base_url = str(base_url).strip().rstrip("/")
        if timeout is not None:
            self.timeout_sec = max(0.2, float(timeout))
        if self._db_path:
            self._init_sqlite()

    # ------------------------------------------------------------------
    # Optional SQLite Job Persistence
    # ------------------------------------------------------------------

    def _init_sqlite(self) -> None:
        import json as _json
        import os as _os
        import sqlite3 as _sqlite3

        try:
            parent = _os.path.dirname(_os.path.abspath(self._db_path))
            if parent:
                _os.makedirs(parent, exist_ok=True)
            with _sqlite3.connect(self._db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS offload_jobs (
                        id TEXT PRIMARY KEY,
                        updated_at TEXT NOT NULL,
                        record_json TEXT NOT NULL
                    )
                    """
                )
                rows = conn.execute(
                    "SELECT record_json FROM offload_jobs ORDER BY updated_at ASC LIMIT ?",
                    (self._max_jobs,),
                ).fetchall()
                for (raw_json,) in rows:
                    try:
                        rec = OffloadJobRecord.from_dict(_json.loads(raw_json))
                        self._jobs[rec.id] = rec
                        if rec.id not in self._job_order:
                            self._job_order.append(rec.id)
                    except Exception:
                        pass
        except Exception:
            pass

    def _persist_job(self, record: OffloadJobRecord) -> None:
        if not self._db_path:
            return
        import json as _json
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(self._db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO offload_jobs (id, updated_at, record_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        updated_at = excluded.updated_at,
                        record_json = excluded.record_json
                    """,
                    (record.id, record.updated_at, _json.dumps(record.to_dict())),
                )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Configuration & Sanitized Auth Helpers
    # ------------------------------------------------------------------

    def refresh_config(
        self,
        config: Optional[Dict[str, Any]] = None,
        project_root: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reloads executor connection parameters and returns a sanitized status summary."""
        with self._lock:
            if project_root is not None:
                self._project_root = project_root
            if config is not None:
                cfg = dict(DEFAULT_REMOTE_EXECUTOR_CONFIG)
                cfg.update(config)
            else:
                cfg = load_remote_executor_config(project_root=self._project_root)

            self.config = cfg
            self.enabled = bool(cfg.get("enabled", False))
            self.host = str(cfg.get("host") or "").strip()
            self.port = int(cfg.get("port", 8790))
            scheme = str(cfg.get("scheme") or "http").strip().lower()
            self.scheme = scheme if scheme in ("http", "https") else "http"
            self._token = str(cfg.get("token") or "").strip()
            self.timeout_sec = float(cfg.get("timeout_sec", 10.0))
            self.label = str(cfg.get("label") or "Ubuntu Executor").strip() or "Ubuntu Executor"
            self.base_url = f"{self.scheme}://{self.host}:{self.port}" if self.host else ""

            return {
                "enabled": self.enabled,
                "configured": self.is_configured(),
                "label": self.label,
                "host": self.host,
                "port": self.port,
                "scheme": self.scheme,
                "token_configured": is_remote_token_configured(self._token),
            }

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url and is_remote_token_configured(self._token))

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Libra-Client-Build": get_client_build_header(),
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
            headers["X-Executor-Token"] = self._token
        return headers

    def _sanitize_error(self, message: Any) -> str:
        text = str(message or "")
        if self._token and self._token in text:
            text = text.replace(self._token, "[REDACTED]")
        return text

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("Remote Ubuntu node host is not configured.")
        method_upper = method.upper()
        clean_path = "/" + path.split("?", 1)[0].lstrip("/")
        url = f"{self.base_url}{path}"
        resp = self._session.request(
            method=method_upper,
            url=url,
            json=payload,
            headers=self._headers(),
            timeout=timeout or self.timeout_sec,
        )
        if resp.status_code >= 400:
            body: Dict[str, Any] = {}
            detail = ""
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    body = parsed
                    detail = str(parsed.get("detail") or parsed.get("error") or parsed)
                else:
                    detail = str(parsed)
            except Exception:
                detail = (resp.text or "")[:200]

            err_code = body.get("error")
            tried = body.get("tried") if isinstance(body.get("tried"), list) else None
            outdated = False
            missing_routes: Optional[List[str]] = None

            if resp.status_code == 404 and err_code == "app_not_found":
                tried_txt = ", ".join(str(t) for t in tried) if tried else str(body.get("app") or "")
                msg = f"{method_upper} {clean_path} -> 404: app_not_found"
                if tried_txt:
                    msg += f" (tried: {tried_txt})"
            elif resp.status_code == 404:
                msg = f"{method_upper} {clean_path} -> 404: {detail or 'Not Found'}"
                if clean_path not in ("/version", "/health"):
                    try:
                        ver = self.fetch_version(timeout=min(2.5, float(timeout or self.timeout_sec)))
                        if ver.get("outdated"):
                            outdated = True
                            missing_routes = list(ver.get("missing_routes") or [])
                            if clean_path not in missing_routes and ver.get("version_missing"):
                                missing_routes = [clean_path] + missing_routes
                            missing_for_msg = (
                                [clean_path]
                                if (ver.get("version_missing") or clean_path in missing_routes)
                                else missing_routes
                            )
                            msg = f"{method_upper} {clean_path} -> 404: {format_outdated_executor_message(missing_for_msg)}"
                    except Exception:
                        pass
            else:
                msg = f"{method_upper} {clean_path} -> {resp.status_code}: {detail}"

            err = RuntimeError(self._sanitize_error(msg))
            setattr(err, "status_code", resp.status_code)
            if err_code is not None:
                setattr(err, "error_code", err_code)
            if tried is not None:
                setattr(err, "tried", tried)
            if outdated:
                setattr(err, "outdated", True)
            if missing_routes is not None:
                setattr(err, "missing_routes", missing_routes)
            raise err
        data = resp.json()
        return data if isinstance(data, dict) else {"result": data}

    # ------------------------------------------------------------------
    # Node Metadata Discovery (Sync + Async)
    # ------------------------------------------------------------------

    def fetch_health(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        try:
            data = self._request_json("GET", "/health", timeout=timeout or 3.0)
            return {"ok": True, "healthy": True, **data}
        except Exception as exc:
            return {"ok": False, "healthy": False, "error": self._sanitize_error(exc)}

    def fetch_version(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        eff_timeout = timeout or 2.5
        try:
            data = self._request_json("GET", "/version", timeout=eff_timeout)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code == 404:
                missing: List[str] = list(REQUIRED_EXECUTOR_ROUTES)
                health_routes: Optional[List[str]] = None
                try:
                    hdata = self._request_json("GET", "/health", timeout=eff_timeout)
                    if isinstance(hdata, dict) and isinstance(hdata.get("routes"), list):
                        health_routes = [str(r) for r in hdata["routes"]]
                        missing = check_node_routes(health_routes)
                        if "/version" not in missing:
                            missing = ["/version"] + missing
                except Exception:
                    pass
                return {
                    "ok": False,
                    "outdated": True,
                    "version_missing": True,
                    "missing_routes": missing,
                    "routes": health_routes or [],
                    "launch_dry_run": False,
                    "message": format_outdated_executor_message(["/version"]),
                }
            return {
                "ok": False,
                "outdated": False,
                "missing_routes": [],
                "error": self._sanitize_error(exc),
                "status_code": status_code,
            }

        raw_proto = data.get("protocol")
        proto: Optional[int] = None
        if raw_proto is not None and not isinstance(raw_proto, bool):
            try:
                proto = int(raw_proto)
            except (TypeError, ValueError):
                proto = None
        build = data.get("build")
        launch_dry_run = bool(data.get("launch_dry_run", False))

        routes = data.get("routes")
        if isinstance(routes, list):
            missing = check_node_routes(routes)
            if missing:
                return {
                    "ok": False,
                    "outdated": True,
                    "missing_routes": missing,
                    "routes": list(routes),
                    "protocol": raw_proto,
                    "build": build,
                    "launch_dry_run": launch_dry_run,
                    "message": format_outdated_executor_message(missing),
                }
            if (proto is not None and proto < 2) or is_outdated_executor_build(build):
                return {
                    "ok": False,
                    "outdated": True,
                    "missing_routes": [],
                    "routes": list(routes),
                    "protocol": raw_proto,
                    "build": build,
                    "launch_dry_run": launch_dry_run,
                    "message": format_outdated_build_message(build),
                }
            return {
                "ok": True,
                "outdated": False,
                "missing_routes": [],
                "routes": list(routes),
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": "",
            }

        if proto is not None and proto < 2:
            return {
                "ok": False,
                "outdated": True,
                "version_missing": True,
                "missing_routes": list(REQUIRED_EXECUTOR_ROUTES),
                "routes": [],
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": format_outdated_executor_message(["/version"]),
            }

        if is_outdated_executor_build(build):
            return {
                "ok": False,
                "outdated": True,
                "missing_routes": [],
                "routes": [],
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": format_outdated_build_message(build),
            }

        return {
            "ok": True,
            "outdated": False,
            "missing_routes": [],
            "routes": [],
            "protocol": raw_proto,
            "build": build,
            "launch_dry_run": launch_dry_run,
            "message": "",
        }

    def fetch_capabilities(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        try:
            data = self._request_json("GET", "/capabilities", timeout=timeout or 4.0)
            return {"ok": True, **data}
        except Exception as exc:
            return {"ok": False, "error": self._sanitize_error(exc)}

    def fetch_system_info(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        try:
            data = self._request_json("GET", "/system", timeout=timeout or 4.0)
            return {"ok": True, **data}
        except Exception as exc:
            return {"ok": False, "error": self._sanitize_error(exc)}

    async def afetch_version(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.fetch_version, timeout)

    async def afetch_capabilities(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.fetch_capabilities, timeout)

    async def afetch_system_info(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.fetch_system_info, timeout)

    # ------------------------------------------------------------------
    # Thread-Safe Job Queue & Observer Lifecycle
    # ------------------------------------------------------------------

    def _emit_job_update(self, record: OffloadJobRecord) -> None:
        cb = self.on_job_update
        if cb is None:
            return
        try:
            cb(copy.deepcopy(record))
        except Exception:
            pass

    def create_job(
        self,
        title: str,
        target: Union[ExecutionTarget, str] = ExecutionTarget.UBUNTU_REMOTE,
        *,
        target_node: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        summary: str = "",
        goal: str = "",
        kind: str = "autonomous_gui",
        max_steps: int = 20,
        pause_after_step: bool = False,
        source_session_id: str = "default",
        scheduled_task_id: Optional[str] = None,
    ) -> OffloadJobRecord:
        resolved_target = _coerce_target(target)
        resolved_node = (
            str(target_node).strip()
            if target_node
            else ("local" if resolved_target == ExecutionTarget.LOCAL else (self.label or self.host or "Ubuntu Executor"))
        )
        now = _utc_now_iso()
        record = OffloadJobRecord(
            id=f"job_{uuid.uuid4().hex[:10]}",
            title=str(title or "Untitled Task").strip() or "Untitled Task",
            target_node=resolved_node,
            status=JobStatus.QUEUED.value,
            created_at=now,
            updated_at=now,
            summary=str(summary or ""),
            result_artifacts=[],
            error="",
            target=resolved_target,
            payload=copy.deepcopy(payload) if isinstance(payload, dict) else {},
            goal=str(goal or title or ""),
            kind=str(kind or "autonomous_gui"),
            steps=[],
            current_step=0,
            max_steps=max(1, int(max_steps or 20)),
            pause_after_step=bool(pause_after_step),
            pending_approval=None,
            source_session_id=str(source_session_id or "default"),
            scheduled_task_id=scheduled_task_id,
        )
        with self._lock:
            self._jobs[record.id] = record
            self._job_order.append(record.id)
            while len(self._job_order) > self._max_jobs:
                oldest_id = self._job_order.pop(0)
                self._jobs.pop(oldest_id, None)
                self._remote_ids.pop(oldest_id, None)
            snapshot = copy.deepcopy(record)
        self._persist_job(snapshot)
        self._emit_job_update(snapshot)
        return snapshot

    def add_job(self, record: OffloadJobRecord) -> OffloadJobRecord:
        """Inserts or replaces a pre-built OffloadJobRecord and notifies observers."""
        rec = copy.deepcopy(record)
        with self._lock:
            self._jobs[rec.id] = rec
            if rec.id not in self._job_order:
                self._job_order.append(rec.id)
            while len(self._job_order) > self._max_jobs:
                oldest_id = self._job_order.pop(0)
                self._jobs.pop(oldest_id, None)
                self._remote_ids.pop(oldest_id, None)
            snapshot = copy.deepcopy(rec)
        self._persist_job(snapshot)
        self._emit_job_update(snapshot)
        return snapshot

    def update_job(
        self,
        job_id: str,
        *,
        status: Optional[Union[JobStatus, str]] = None,
        summary: Optional[str] = None,
        result_artifacts: Optional[List[Dict[str, Any]]] = None,
        error: Optional[str] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        append_step: Optional[Dict[str, Any]] = None,
        current_step: Optional[int] = None,
        max_steps: Optional[int] = None,
        pause_after_step: Optional[bool] = None,
        pending_approval: Any = ...,
    ) -> Optional[OffloadJobRecord]:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            if status is not None:
                record.status = _coerce_status(status)
            if summary is not None:
                record.summary = str(summary)
            if result_artifacts is not None:
                record.result_artifacts = copy.deepcopy(result_artifacts)
            if error is not None:
                record.error = self._sanitize_error(error)
            if steps is not None:
                record.steps = copy.deepcopy(steps)
            if append_step is not None and isinstance(append_step, dict):
                record.steps.append(copy.deepcopy(append_step))
            if current_step is not None:
                record.current_step = int(current_step)
            if max_steps is not None:
                record.max_steps = max(1, int(max_steps))
            if pause_after_step is not None:
                record.pause_after_step = bool(pause_after_step)
            if pending_approval is not ...:
                record.pending_approval = copy.deepcopy(pending_approval) if isinstance(pending_approval, dict) else None
            record.updated_at = _utc_now_iso()
            snapshot = copy.deepcopy(record)
        self._persist_job(snapshot)
        self._emit_job_update(snapshot)
        return snapshot

    def get_job(self, job_id: str) -> Optional[OffloadJobRecord]:
        with self._lock:
            rec = self._jobs.get(job_id)
            return copy.deepcopy(rec) if rec is not None else None

    def get_active_job(self) -> Optional[OffloadJobRecord]:
        """Returns the most recent non-terminal job, or None."""
        with self._lock:
            for jid in reversed(self._job_order):
                rec = self._jobs.get(jid)
                if rec is not None and rec.status not in _TERMINAL_STATUSES:
                    return copy.deepcopy(rec)
        return None

    def list_jobs(
        self,
        *,
        target: Optional[Union[ExecutionTarget, str]] = None,
        status: Optional[Union[JobStatus, str]] = None,
    ) -> List[OffloadJobRecord]:
        target_filter = _coerce_target(target) if target is not None else None
        status_filter = _coerce_status(status) if status is not None else None
        with self._lock:
            ordered = [self._jobs[jid] for jid in reversed(self._job_order) if jid in self._jobs]
            result: List[OffloadJobRecord] = []
            for rec in ordered:
                if target_filter is not None and rec.target != target_filter:
                    continue
                if status_filter is not None and rec.status != status_filter:
                    continue
                result.append(copy.deepcopy(rec))
            return result

    # ------------------------------------------------------------------
    # Task Dispatch, Lifecycle Controls (Pause/Resume/Takeover/Approve)
    # ------------------------------------------------------------------

    def decide_target(
        self,
        *,
        prefer_remote: bool = False,
        requires_local_os: bool = False,
    ) -> ExecutionTarget:
        """Selects whether a task should execute on the Main PC or offload to Ubuntu."""
        if requires_local_os:
            return ExecutionTarget.LOCAL
        if prefer_remote and self.is_configured():
            return ExecutionTarget.UBUNTU_REMOTE
        return ExecutionTarget.LOCAL

    def submit_task(
        self,
        title: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        target: Union[ExecutionTarget, str] = ExecutionTarget.UBUNTU_REMOTE,
        local_handler: Optional[Callable[[Dict[str, Any]], Any]] = None,
        goal: str = "",
        kind: str = "autonomous_gui",
        max_steps: int = 20,
        pause_after_step: bool = False,
        source_session_id: str = "default",
        scheduled_task_id: Optional[str] = None,
    ) -> OffloadJobRecord:
        """
        Submits a task locally (via `local_handler`) or to the remote Ubuntu node (`/tasks/submit`).
        Gracefully handles GUI-only Ubuntu nodes that do not yet expose `/tasks/submit`.
        """
        resolved_target = _coerce_target(target)
        task_payload = copy.deepcopy(payload) if isinstance(payload, dict) else {}
        rec = self.create_job(
            title=title,
            target=resolved_target,
            payload=task_payload,
            goal=goal or title,
            kind=kind,
            max_steps=max_steps,
            pause_after_step=pause_after_step,
            source_session_id=source_session_id,
            scheduled_task_id=scheduled_task_id,
        )

        if resolved_target == ExecutionTarget.LOCAL:
            if local_handler is None:
                return rec
            self.update_job(rec.id, status=JobStatus.RUNNING)
            try:
                outcome = local_handler(copy.deepcopy(task_payload))
                if isinstance(outcome, dict):
                    summary = str(outcome.get("summary") or outcome.get("message") or "Completed locally.")
                    artifacts = outcome.get("result_artifacts")
                    return self.update_job(
                        rec.id,
                        status=JobStatus.COMPLETED,
                        summary=summary,
                        result_artifacts=artifacts if isinstance(artifacts, list) else [],
                    ) or rec
                return self.update_job(
                    rec.id,
                    status=JobStatus.COMPLETED,
                    summary=str(outcome) if outcome is not None else "Completed locally.",
                ) or rec
            except Exception as exc:
                return self.update_job(
                    rec.id,
                    status=JobStatus.FAILED,
                    error=self._sanitize_error(exc),
                ) or rec

        # Remote Ubuntu dispatch
        if not self.base_url:
            return self.update_job(
                rec.id,
                status=JobStatus.FAILED,
                error="Remote Ubuntu node is not configured.",
            ) or rec

        try:
            body = {
                "job_id": rec.id,
                "title": rec.title,
                "goal": rec.goal,
                "kind": rec.kind,
                "payload": task_payload,
                "max_steps": rec.max_steps,
                "pause_after_step": rec.pause_after_step,
            }
            resp = self._request_json("POST", "/tasks/submit", payload=body)
            remote_id = str(resp.get("id") or resp.get("job_id") or rec.id)
            with self._lock:
                self._remote_ids[rec.id] = remote_id
            resp_status = resp.get("status", JobStatus.RUNNING.value)
            artifacts = resp.get("result_artifacts")
            return self.update_job(
                rec.id,
                status=resp_status,
                summary=str(resp.get("summary") or f"Submitted to {rec.target_node}."),
                result_artifacts=artifacts if isinstance(artifacts, list) else None,
                error=str(resp.get("error") or ""),
            ) or rec
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code in (404, 405, 501):
                err_msg = (
                    "Remote node does not yet expose /tasks/submit "
                    "(currently operating as GUI/browser offload node)."
                )
            else:
                err_msg = self._sanitize_error(exc)
            return self.update_job(
                rec.id,
                status=JobStatus.FAILED,
                error=err_msg,
            ) or rec

    def pause_task(
        self,
        job_id: str,
        *,
        after_current_step: bool = True,
        reason: str = "",
    ) -> Optional[OffloadJobRecord]:
        rec = self.get_job(job_id)
        if rec is None or rec.status in _TERMINAL_STATUSES:
            return rec
        if rec.target == ExecutionTarget.UBUNTU_REMOTE and self.base_url:
            with self._lock:
                remote_id = self._remote_ids.get(job_id, job_id)
            try:
                self._request_json(
                    "POST",
                    f"/tasks/{remote_id}/pause",
                    payload={"after_current_step": bool(after_current_step), "reason": str(reason or "")},
                )
            except Exception:
                pass
        if after_current_step and rec.status == JobStatus.RUNNING.value:
            return self.update_job(
                job_id,
                pause_after_step=True,
                summary=reason or "Will pause after the current step completes.",
            )
        return self.update_job(
            job_id,
            status=JobStatus.PAUSED,
            pause_after_step=bool(after_current_step),
            summary=reason or "Paused.",
        )

    def resume_task(
        self,
        job_id: str,
        *,
        instruction: Optional[str] = None,
    ) -> Optional[OffloadJobRecord]:
        rec = self.get_job(job_id)
        if rec is None or rec.status in _TERMINAL_STATUSES:
            return rec
        if rec.target == ExecutionTarget.UBUNTU_REMOTE and self.base_url:
            with self._lock:
                remote_id = self._remote_ids.get(job_id, job_id)
            try:
                self._request_json(
                    "POST",
                    f"/tasks/{remote_id}/resume",
                    payload={"instruction": instruction},
                )
            except Exception:
                pass
        note = f"Resumed ({instruction})" if instruction else "Resumed."
        return self.update_job(
            job_id,
            status=JobStatus.RUNNING,
            pause_after_step=False,
            pending_approval=None,
            summary=note,
        )

    def takeover_task(
        self,
        job_id: str,
        *,
        active: bool = True,
        handoff_note: str = "",
    ) -> Optional[OffloadJobRecord]:
        rec = self.get_job(job_id)
        if rec is None or rec.status in _TERMINAL_STATUSES:
            return rec
        if rec.target == ExecutionTarget.UBUNTU_REMOTE and self.base_url:
            with self._lock:
                remote_id = self._remote_ids.get(job_id, job_id)
            try:
                self._request_json(
                    "POST",
                    f"/tasks/{remote_id}/takeover",
                    payload={"active": bool(active), "handoff_note": str(handoff_note or "")},
                )
            except Exception:
                pass
        new_status = JobStatus.USER_TAKEOVER if active else JobStatus.RUNNING
        note = handoff_note or ("User took manual control." if active else "Control handed back to Libra.")
        return self.update_job(job_id, status=new_status, pause_after_step=False, summary=note)

    def approve_task(
        self,
        job_id: str,
        approval_id: str,
        approved: bool,
    ) -> Optional[OffloadJobRecord]:
        rec = self.get_job(job_id)
        if rec is None or rec.status in _TERMINAL_STATUSES:
            return rec
        if rec.target == ExecutionTarget.UBUNTU_REMOTE and self.base_url:
            with self._lock:
                remote_id = self._remote_ids.get(job_id, job_id)
            try:
                self._request_json(
                    "POST",
                    f"/tasks/{remote_id}/approve",
                    payload={"approval_id": str(approval_id), "approved": bool(approved)},
                )
            except Exception:
                pass
        next_status = JobStatus.RUNNING if approved else JobStatus.PAUSED
        msg = "Action approved — continuing." if approved else "Action rejected — paused for instructions."
        return self.update_job(
            job_id,
            status=next_status,
            pending_approval=None,
            summary=msg,
        )

    def emergency_stop(self) -> Dict[str, Any]:
        """Cancels all active jobs locally and issues POST /tasks/emergency_stop to Ubuntu node."""
        cancelled_ids: List[str] = []
        if self.base_url:
            try:
                self._request_json("POST", "/tasks/emergency_stop")
            except Exception:
                pass
        for rec in self.list_jobs():
            if rec.status not in _TERMINAL_STATUSES:
                self.update_job(rec.id, status=JobStatus.CANCELLED, pending_approval=None, summary="Emergency stopped.")
                cancelled_ids.append(rec.id)
        return {"status": "stopped", "cancelled_ids": cancelled_ids}

    def poll_task(self, job_id: str) -> Optional[OffloadJobRecord]:
        """Polls remote node `/tasks/{id}` for status/artifacts updates."""
        rec = self.get_job(job_id)
        if rec is None:
            return None
        if rec.target == ExecutionTarget.LOCAL or rec.status in _TERMINAL_STATUSES:
            return rec
        if not self.base_url:
            return rec

        with self._lock:
            remote_id = self._remote_ids.get(job_id, job_id)

        try:
            resp = self._request_json("GET", f"/tasks/{remote_id}")
            artifacts = resp.get("result_artifacts")
            return self.update_job(
                job_id,
                status=resp.get("status", rec.status),
                summary=resp.get("summary", rec.summary),
                result_artifacts=artifacts if isinstance(artifacts, list) else None,
                error=resp.get("error", rec.error),
                steps=resp.get("steps") if isinstance(resp.get("steps"), list) else None,
                current_step=resp.get("current_step") if resp.get("current_step") is not None else None,
                pending_approval=resp.get("pending_approval") if "pending_approval" in resp else ...,
            )
        except Exception as exc:
            return self.update_job(
                job_id,
                error=self._sanitize_error(exc),
            )

    def cancel_task(self, job_id: str) -> Optional[OffloadJobRecord]:
        """Cancels a queued/running task locally and (best-effort) on the remote node."""
        rec = self.get_job(job_id)
        if rec is None:
            return None
        if rec.status in _TERMINAL_STATUSES:
            return rec

        if rec.target == ExecutionTarget.UBUNTU_REMOTE and self.base_url:
            with self._lock:
                remote_id = self._remote_ids.get(job_id, job_id)
            try:
                self._request_json("POST", f"/tasks/{remote_id}/cancel")
            except Exception:
                pass

        return self.update_job(
            job_id,
            status=JobStatus.CANCELLED,
            pending_approval=None,
            summary=rec.summary or "Cancelled.",
        )

    async def asubmit_task(
        self,
        title: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        target: Union[ExecutionTarget, str] = ExecutionTarget.UBUNTU_REMOTE,
        local_handler: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> OffloadJobRecord:
        return await asyncio.to_thread(
            self.submit_task,
            title,
            payload,
            target=target,
            local_handler=local_handler,
        )

    async def apoll_task(self, job_id: str) -> Optional[OffloadJobRecord]:
        return await asyncio.to_thread(self.poll_task, job_id)

    async def acancel_task(self, job_id: str) -> Optional[OffloadJobRecord]:
        return await asyncio.to_thread(self.cancel_task, job_id)
