"""
M1 Core Foundation Verification Tests (F1, F2, F3, F4):
- Unified Atomic Configuration Manager (`core/config_manager.py`)
- Unified Daily Briefing Engine (`core/briefing.py`)
- Multi-Tenant Memory & Session Integrity (`core/memory.py`)
- Remote Executor Persistence, Hot-Reload (`core/llm.py`, `tools/remote_gui_control.py`),
  `RemoteTaskClient` (`core/remote_task_client.py`), and Node `/capabilities` + `/system`
  (`remote_node/executor_server.py`).
"""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.briefing import BriefingAndWorkspaces
from core.config_manager import (
    deep_merge,
    load_merged_config,
    load_section,
    read_local_config,
    save_local_config_section,
)
from core.llm import LocalLLM
from core.memory import MemoryCore
from core.remote_task_client import ExecutionTarget, JobStatus, OffloadJobRecord, RemoteTaskClient
from remote_node.executor_server import ExecutorBackend, create_app
from tools.remote_gui_control import (
    RemoteGUIControlAgent,
    build_novnc_url,
    create_gui_control_agent,
    get_remote_executor_status_copy,
    load_remote_executor_config,
    save_remote_executor_config,
)


# ---------------------------------------------------------------------------
# F1: Unified Atomic Config System
# ---------------------------------------------------------------------------


def test_config_manager_preserves_unrelated_secrets_and_never_touches_tracked_config(tmp_path):
    base_cfg = {
        "web_server": {"host": "127.0.0.1", "port": 8765, "admin_email": "REDACTED"},
        "remote_executor": {"enabled": False, "host": "", "port": 8790},
    }
    local_cfg = {
        "web_server": {"access_token": "super-secret-web-token-1234", "admin_email": "owner@example.com"},
        "google_oauth": {"client_id": "cid-123", "client_secret": "csec-456"},
    }
    base_path = tmp_path / "config.json"
    local_path = tmp_path / "config.local.json"
    base_path.write_text(json.dumps(base_cfg, indent=2), encoding="utf-8")
    local_path.write_text(json.dumps(local_cfg, indent=2), encoding="utf-8")
    original_base_text = base_path.read_text(encoding="utf-8")

    saved = save_local_config_section(
        "remote_executor",
        {"enabled": True, "host": "100.64.0.10", "token": "exec-secret-9999"},
        project_root=str(tmp_path),
    )

    assert saved["enabled"] is True
    assert saved["host"] == "100.64.0.10"
    # Tracked config.json untouched
    assert base_path.read_text(encoding="utf-8") == original_base_text

    # Unrelated secrets preserved in config.local.json
    local_after = read_local_config(project_root=str(tmp_path))
    assert local_after["web_server"]["access_token"] == "super-secret-web-token-1234"
    assert local_after["google_oauth"]["client_secret"] == "csec-456"
    assert local_after["remote_executor"]["host"] == "100.64.0.10"

    merged = load_merged_config(project_root=str(tmp_path))
    assert merged["web_server"]["port"] == 8765
    assert merged["web_server"]["admin_email"] == "owner@example.com"
    assert merged["remote_executor"]["port"] == 8790
    assert merged["remote_executor"]["enabled"] is True


def test_config_manager_raises_on_corrupt_local_json_without_clobbering(tmp_path):
    local_path = tmp_path / "config.local.json"
    corrupt = '{"web_server": {"access_token": "keep-me"}, INVALID'
    local_path.write_text(corrupt, encoding="utf-8")

    with pytest.raises(ValueError):
        read_local_config(project_root=str(tmp_path))

    with pytest.raises(ValueError):
        save_local_config_section("remote_executor", {"enabled": True}, project_root=str(tmp_path))

    # Original corrupt file must NOT be wiped
    assert local_path.read_text(encoding="utf-8") == corrupt


def test_config_manager_concurrent_section_writes(tmp_path):
    errors = []

    def writer(idx: int):
        try:
            save_local_config_section(
                f"section_{idx}",
                {"value": idx},
                project_root=str(tmp_path),
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    local = read_local_config(project_root=str(tmp_path))
    for i in range(12):
        assert local[f"section_{i}"]["value"] == i


def test_config_json_defaults_are_safe():
    sec = load_section("web_server")
    assert sec.get("host") == "127.0.0.1"
    re_sec = load_section("remote_executor")
    assert re_sec.get("enabled") is False


# ---------------------------------------------------------------------------
# F2: Single Unified Daily Briefing Engine
# ---------------------------------------------------------------------------


def test_unified_briefing_schema_cache_and_offline_fallback(tmp_path, monkeypatch):
    mem = MemoryCore(db_path=str(tmp_path / "briefing_mem.db"))
    mem.set_preference("city", "Singapore")

    class OfflineMonitor:
        def get_system_vitals(self):
            return {"cpu_percent": 18.5, "ram_percent": 42.0, "gpu_temp_c": None}

    class DummyScheduler:
        def get_due_reminders(self):
            return []

        def list_reminders(self):
            return []

    engine = BriefingAndWorkspaces(
        scheduler=DummyScheduler(),
        monitor=OfflineMonitor(),
        memory=mem,
        dispatcher=None,
        model_mgr=None,
        file_mgr=None,
        llm=None,
    )

    # Simulate offline weather and offline Ollama so deterministic fallback runs fast
    monkeypatch.setattr("core.briefing.requests.get", MagicMock(side_effect=OSError("offline")))
    monkeypatch.setattr("core.briefing.requests.post", MagicMock(side_effect=OSError("offline")))

    card1 = engine.generate_tactical_briefing(force=True, deliver_audio=False)
    assert isinstance(card1, dict)
    assert card1["cached"] is False
    assert card1["city"] == "Singapore"
    assert isinstance(card1["bullets"], list) and len(card1["bullets"]) == 3
    assert all(b.startswith("• ") for b in card1["bullets"])
    assert isinstance(card1["spoken_text"], str) and len(card1["spoken_text"]) > 0
    assert card1["telemetry"]["weather"]["available"] is False
    assert card1["telemetry"]["weather"]["temp_c"] is None
    assert card1["telemetry"]["hardware"]["gpu_temp_c"] is None
    assert "31°C" not in card1["bullets"][0]

    # Second call on a brand-new instance (simulating restart) must hit SQLite daily cache
    engine2 = BriefingAndWorkspaces(
        scheduler=DummyScheduler(),
        monitor=OfflineMonitor(),
        memory=mem,
        dispatcher=None,
        model_mgr=None,
        file_mgr=None,
        llm=None,
    )
    card2 = engine2.generate_tactical_briefing(force=False, deliver_audio=False)
    assert card2["cached"] is True
    assert card2["bullets"] == card1["bullets"]

    # Chat entrypoint `generate_briefing` must share the exact same daily card
    chat_res = engine2.generate_briefing(force=False, dry_run=False)
    assert str(chat_res) == "\n".join(card1["bullets"])


# ---------------------------------------------------------------------------
# F3: Multi-Tenant Memory & Session Integrity
# ---------------------------------------------------------------------------


def test_memory_session_ownership_and_vault_isolation(tmp_path):
    mem = MemoryCore(db_path=str(tmp_path / "multi_mem.db"))
    sid = mem.create_session(session_id="sess_alice_1", title="Alice Thread", user_email="alice@example.com")
    assert sid == "sess_alice_1"
    assert mem.get_session_owner("sess_alice_1") == "alice@example.com"

    # Another user cannot hijack Alice's session via ON CONFLICT
    with pytest.raises(PermissionError):
        mem.create_session(session_id="sess_alice_1", title="Hijack", user_email="bob@example.com")

    assert mem.get_session("sess_alice_1", user_email="alice@example.com") is not None
    assert mem.get_session("sess_alice_1", user_email="bob@example.com") is None

    # Vault guest namespace exclusion & value preservation on pin toggle
    mem.upsert_semantic_fact("host", "theme", "warm brass", category="preferences", role="host")
    mem.upsert_semantic_fact(
        "user", "color", "green", category="preferences",
        user_email="guest-1@guest.libra.local", role="guest"
    )

    all_facts = mem.get_all_vault_facts(exclude_guest_namespaces=False)
    host_only_facts = mem.get_all_vault_facts(exclude_guest_namespaces=True)
    assert len(all_facts) > len(host_only_facts)
    assert all(not str(f.get("entity", "")).startswith("user:") and not str(f.get("category", "")).startswith("user:") for f in host_only_facts)
    assert len(host_only_facts) >= 1

    fid = host_only_facts[0]["id"]
    orig_val = host_only_facts[0]["value"]
    assert mem.update_vault_fact(fid, pinned=True) is True
    assert mem.update_vault_fact(fid, value=None, category="design") is True
    refreshed = [f for f in mem.get_all_vault_facts(exclude_guest_namespaces=True) if f["id"] == fid][0]
    assert refreshed["value"] == orig_val
    assert refreshed["category"] == "design"
    assert bool(refreshed["pinned"]) is True
    mem.close()


# ---------------------------------------------------------------------------
# F4: Remote Executor Persistence, Hot-Reload, RemoteTaskClient & Node API
# ---------------------------------------------------------------------------


def test_remote_executor_save_hot_reload_and_novnc(tmp_path, monkeypatch):
    for k in list(os.environ.keys()):
        if k.startswith("LIBRA_REMOTE_EXECUTOR_"):
            monkeypatch.delenv(k, raising=False)

    # Seed existing auth config in config.local.json
    save_local_config_section("web_server", {"access_token": "auth-keep-9876"}, project_root=str(tmp_path))

    saved = save_remote_executor_config(
        {
            "enabled": True,
            "host": "100.88.1.22",
            "port": 8790,
            "novnc_port": 6080,
            "token": "ubuntu-exec-token-xyz",
            "label": "Chen Ubuntu",
        },
        project_root=str(tmp_path),
    )
    assert saved["enabled"] is True
    assert saved["token_configured"] is True
    assert read_local_config(project_root=str(tmp_path))["web_server"]["access_token"] == "auth-keep-9876"

    # Masked token update must preserve existing token
    saved2 = save_remote_executor_config({"token": "••••••••", "label": "Ubuntu Box"}, project_root=str(tmp_path))
    assert saved2["token"] == "ubuntu-exec-token-xyz"
    assert saved2["label"] == "Ubuntu Box"

    # noVNC URL builder supports view_only flag
    assert "view_only=true" not in build_novnc_url(saved2, view_only=False)
    assert "view_only=true" in build_novnc_url(saved2, view_only=True)

    # Status copy never mentions raw config.local.json
    copy_off = get_remote_executor_status_copy({"enabled": False})
    assert "config.local.json" not in copy_off

    # Hot-reload on LocalLLM (lightweight instance via __new__)
    dummy_llm = LocalLLM.__new__(LocalLLM)
    dummy_llm.gui_control = None
    recorded_providers = []
    dummy_llm.spatial = SimpleNamespace(set_remote_frame_provider=lambda fn: recorded_providers.append(fn))

    events = []
    res = dummy_llm.reload_remote_executor(on_action_callback=events.append, project_root=str(tmp_path))
    assert res["is_remote"] is True
    assert isinstance(dummy_llm.gui_control, RemoteGUIControlAgent)
    assert callable(recorded_providers[-1])

    # Action callback emits structured event
    dummy_llm.gui_control._emit_action("click", "clicked test", True)
    assert len(events) == 1 and events[0]["action"] == "click" and events[0]["ok"] is True

    # Disabling hot-reloads back to local GUIControlAgent and clears remote frame provider
    save_remote_executor_config({"enabled": False}, project_root=str(tmp_path))
    res_off = dummy_llm.reload_remote_executor(project_root=str(tmp_path))
    assert res_off["is_remote"] is False
    assert recorded_providers[-1] is None


def test_executor_server_capabilities_system_and_remote_task_client():
    backend = ExecutorBackend(display=":99")
    app = create_app(backend=backend, token="unit-test-token-12345")
    client = TestClient(app)

    # Unauthorized requests rejected
    assert client.get("/capabilities").status_code == 401
    assert client.get("/system").status_code == 401

    headers = {"Authorization": "Bearer unit-test-token-12345"}
    cap = client.get("/capabilities", headers=headers)
    assert cap.status_code == 200
    cap_data = cap.json()
    assert cap_data["gui_control"] is True
    assert cap_data["task_offload_ready"] is True
    assert "browser_cdp" in cap_data

    sys_resp = client.get("/system", headers=headers)
    assert sys_resp.status_code == 200
    sys_data = sys_resp.json()
    assert sys_data["cpu_count"] >= 1
    assert "os" in sys_data

    # RemoteTaskClient job lifecycle + live capabilities/system parsing via TestClient session
    class _Adapter:
        def request(self, method, url, json=None, params=None, headers=None, timeout=None):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            return client.request(method=method, url=path, json=json, params=params, headers=headers)

    rtc = RemoteTaskClient(
        config={"enabled": True, "host": "100.88.1.22", "port": 8790, "scheme": "http", "token": "unit-test-token-12345"},
        session=_Adapter(),
    )
    caps = rtc.fetch_capabilities()
    assert caps["ok"] is True and caps["task_offload_ready"] is True
    sysinfo = rtc.fetch_system_info()
    assert sysinfo["ok"] is True and sysinfo["cpu_count"] >= 1

    rec = rtc.create_job("Analyze dataset on Ubuntu", target=ExecutionTarget.UBUNTU_REMOTE)
    assert isinstance(rec, OffloadJobRecord)
    assert rec.status == JobStatus.QUEUED.value
    updated = rtc.update_job(rec.id, status=JobStatus.COMPLETED, summary="Finished cleanly")
    assert updated is not None and updated.status == JobStatus.COMPLETED.value
    assert rtc.list_jobs()[0].summary == "Finished cleanly"
