"""
M6 Routing, Conversational Skill Management, F5 Isolation, & Desktop UI Tests:
1. General multi-step Ubuntu routing (YouTube / Chrome) when configured vs. unconfigured (incl. B2 eager runner regression)
2. Local fallback ("local") preserving M1-M5 and guaranteeing zero _bypass_ubuntu_proposal_once leak across turns (B3)
3. Teach / Train Mode conversational Ubuntu dispatch (train_mode=True, phrasing variants, unconfigured, legacy callback)
4. Learned Ubuntu skill chat commands (list / forget / dry_run safety B1 / trailing punctuation B4)
5. Strict F5 remote_web & guest isolation blocking all Ubuntu routing, Teach/Train, and skill commands (B5)
6. RemoteNodeController dependency wiring & spatial.set_remote_frame_provider + pre-existing skill_memory adoption
7. UbuntuLiveView Train Mode toggle bidirectional sync & submission (preserving M5 test_f24 contract)
8. UbuntuLiveView live step verification indicators, reflection thought, theme tone preservation, & completion status mapping
9. UbuntuLiveView Learned Skills drawer tab (SkillCard step summary, Run Skill, Forget, Save Last Run as Skill + 0-step guard)
10. UbuntuLiveView zero-reload noVNC & Obsidian Linen / Alabaster Folio palette compliance (zero banned hex codes)
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

from core.llm import LocalLLM
from core.memory import SemanticMemory
from core.orchestrator import SupervisorHub
from core.remote_task_client import RemoteTaskClient
from tools.computer_use_agent import AutonomousComputerUseAgent
from core.scheduler import ReminderEngine
from tools.ubuntu_skill_memory import UbuntuSkillMemory
from ui.services.remote_node_controller import RemoteNodeController
from ui.views.ubuntu_live_view import UbuntuLiveView


# ---------------------------------------------------------------------------
# Shared Fixtures & Helpers (100% Isolated from real assets/)
# ---------------------------------------------------------------------------

BANNED_HEX_RE = re.compile(
    r"#(?:a855f7|c084fc|818cf8|6366f1|9333ea|8b5cf6|7c3aed|6d28d9|"
    r"00f2fe|00ffcc|00d2ff|38bdf8|00ffff|00f0ff|06b6d4|22d3ee|00e5ff)",
    re.IGNORECASE,
)


@pytest.fixture(scope="module")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class FakeWebPage:
    def __init__(self):
        self.bg_colors = []
        self.js_calls: List[str] = []

    def setBackgroundColor(self, color):
        self.bg_colors.append(color)

    def runJavaScript(self, script: str):
        self.js_calls.append(script)


class FakeWebEngineView(QWidget):
    """Lightweight QWebEngineView stand-in for headless Linux verification."""

    loadFinished = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page = FakeWebPage()
        self.urls_loaded: List[str] = []

    def page(self):
        return self._page

    def setUrl(self, qurl):
        self.urls_loaded.append(qurl.toString())


@pytest.fixture
def isolated_skill_env(tmp_path, monkeypatch):
    """Creates isolated LIBRA_MEMORY_DB + LIBRA_VAULT_DIR and returns (memory, skill_memory, db_path, vault_dir)."""
    db_path = tmp_path / "m6_routing_memory.db"
    vault_dir = tmp_path / "m6_routing_vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LIBRA_MEMORY_DB", str(db_path))
    monkeypatch.setenv("LIBRA_VAULT_DIR", str(vault_dir))
    mem = SemanticMemory(db_path=str(db_path), vault_dir=str(vault_dir))
    sk_mem = UbuntuSkillMemory(memory=mem)
    yield mem, sk_mem, db_path, vault_dir
    if getattr(mem, "_vault_observer", None) is not None:
        try:
            mem._vault_observer.stop()
        except Exception:
            pass


def _make_routing_hub(
    isolated_skill_env,
    *,
    ubuntu_configured: bool = True,
    with_runner: bool = False,
    custom_callback: Any = None,
) -> Tuple[SupervisorHub, LocalLLM, List[Tuple[str, Dict[str, Any]]], List[str]]:
    """
    Constructs a lightweight LocalLLM (via LocalLLM.__new__) + SupervisorHub
    wired with isolated SemanticMemory & UbuntuSkillMemory, optional configured/unconfigured
    RemoteTaskClient, optional runner, and a recording submit_callback.
    """
    mem, sk_mem, _db_path, _vault_dir = isolated_skill_env
    dispatched: List[Tuple[str, Dict[str, Any]]] = []
    local_plan_calls: List[str] = []

    llm = LocalLLM.__new__(LocalLLM)
    llm.memory = mem
    llm.ubuntu_skill_memory = sk_mem
    llm.gui_control = SimpleNamespace(is_remote=False)
    llm.pending_ubuntu_offload = None
    llm.pending_ubuntu_approval = None
    llm._bypass_ubuntu_proposal_once = False
    llm.pending_app_launch_confirmation = None
    llm.pending_chrome_profile = None
    llm.pending_clarification = None
    llm.pending_confirmation = None
    llm.active_session_id = "default"
    llm.scheduler = ReminderEngine(db_filename=":memory:")
    llm._record_turn = lambda _u, _a: None
    llm.last_token_metrics = {}

    # SupervisorHub required attributes
    llm.scratchpad = SimpleNamespace(init_plan=lambda **kw: None, subtasks=[])
    llm.clarifier = None
    llm.refiner = None
    llm.sentiment = None
    llm.distiller = None
    llm.artifacts = None
    llm.data_scientist = None
    llm.utility_belt = None
    llm.window_engine = None
    llm.idle_daemon = None
    llm.connector_registry = None

    if ubuntu_configured:
        llm.remote_task_client = RemoteTaskClient(
            config={
                "enabled": True,
                "host": "100.64.0.10",
                "port": 8790,
                "token": "libra-m6-valid-secret-token",
            }
        )
    else:
        llm.remote_task_client = RemoteTaskClient(
            config={"enabled": False, "host": "", "token": ""}
        )

    if with_runner:
        llm.ubuntu_autonomous_runner = SimpleNamespace(
            skill_memory=sk_mem,
            get_active_job_id=lambda: None,
        )
    else:
        llm.ubuntu_autonomous_runner = None

    if custom_callback is not None:
        llm.ubuntu_offload_callback = custom_callback
    else:
        def _submit_cb(goal: str, **kw):
            dispatched.append((goal, dict(kw)))
            return {"job_id": f"job_{len(dispatched)}"}

        llm.ubuntu_offload_callback = _submit_cb

    def _stub_plan(
        prompt: str,
        dry_run: bool = False,
        client_scope: str = "local_desktop",
        **_kw,
    ):
        # Mirror real LocalLLM.plan() calling _handle_ubuntu_conversation_flow first
        ub = llm._handle_ubuntu_conversation_flow(prompt, dry_run=dry_run, client_scope=client_scope)
        if ub is not None and "_continue_local_prompt" not in ub:
            return ub
        local_plan_calls.append(prompt)
        return {"action": "chat", "status": "ok", "voice_response": f"local:{prompt}"}

    llm.plan = _stub_plan

    hub = SupervisorHub(llm=llm)
    return hub, llm, dispatched, local_plan_calls


def _make_configured_controller(tmp_path, *, skill_memory: Optional[UbuntuSkillMemory] = None) -> RemoteNodeController:
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        '{"remote_executor": {"enabled": true, "host": "100.64.0.10", "port": 8790, "novnc_port": 6080, "token": "libra-m6-secret-token-2026"}}',
        encoding="utf-8",
    )
    if skill_memory is None:
        skill_memory = UbuntuSkillMemory(
            db_path=str(tmp_path / "ui_skills.db"),
            vault_dir=str(tmp_path / "ui_vault"),
        )
    return RemoteNodeController(
        project_root=str(tmp_path),
        skill_memory=skill_memory,
        auto_poll=False,
    )


# ---------------------------------------------------------------------------
# PART A: Routing, Skill Chat Commands & F5 Isolation (Tests 1–5)
# ---------------------------------------------------------------------------

def test_m6_routing_general_multistep_youtube_chrome_configured_vs_unconfigured(
    isolated_skill_env, monkeypatch
):
    cu_calls: List[str] = []
    monkeypatch.setattr(
        AutonomousComputerUseAgent,
        "execute_task",
        lambda self, goal, dry_run=False: (
            cu_calls.append(goal),
            {"action": "computer_use_agent", "status": "success", "goal": goal},
        )[1],
    )

    # 1. Configured Ubuntu -> proposes Ubuntu offload BEFORE local web-search / ComputerUseAgent
    hub, llm, dispatched, local_calls = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True, with_runner=True
    )
    yt_prompt = "open YouTube and search for python projects and click a random video"
    res = hub.plan_or_execute(yt_prompt, dry_run=False, client_scope="local_desktop")
    assert res["action"] == "ubuntu_offload_proposal"
    assert res["status"] == "awaiting_confirmation"
    assert llm.pending_ubuntu_offload is not None
    assert cu_calls == []
    assert local_calls == []

    # Confirming with "yes" dispatches the saved goal
    confirm = hub.plan_or_execute("yes", dry_run=False, client_scope="local_desktop")
    assert confirm["action"] == "ubuntu_offload"
    assert confirm["status"] == "submitted"
    assert len(dispatched) == 1
    assert dispatched[-1][0] == yt_prompt

    # Chrome + YouTube prompt that matches AutonomousComputerUseAgent MUST still propose Ubuntu first
    chrome_prompt = "open chrome and then youtube.com, search for lofi beats and click play"
    assert AutonomousComputerUseAgent.is_computer_use_prompt(chrome_prompt) is True
    res2 = hub.plan_or_execute(chrome_prompt, dry_run=False, client_scope="local_desktop")
    assert res2["action"] == "ubuntu_offload_proposal"
    assert res2["status"] == "awaiting_confirmation"
    assert cu_calls == []

    # Also test B4 phrasing: "open my chrome and search for python projects" & "open the browser and go to youtube"
    llm.pending_ubuntu_offload = None
    res3 = hub.plan_or_execute(
        "open my chrome and search for python projects", dry_run=False, client_scope="local_desktop"
    )
    assert res3["action"] == "ubuntu_offload_proposal"
    llm.pending_ubuntu_offload = None
    res4 = hub.plan_or_execute(
        "open the browser and go to youtube and search python", dry_run=False, client_scope="local_desktop"
    )
    assert res4["action"] == "ubuntu_offload_proposal"

    # 2. Unconfigured Ubuntu (EVEN WITH eager runner attached — Regression test for B2)
    hub_unconf, llm_unconf, disp_unconf, local_unconf = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=False, with_runner=True
    )
    res_unconf = hub_unconf.plan_or_execute(yt_prompt, dry_run=False, client_scope="local_desktop")
    assert res_unconf["action"] != "ubuntu_offload_proposal"
    assert llm_unconf.pending_ubuntu_offload is None
    assert disp_unconf == []
    assert len(local_unconf) == 1


def test_m6_routing_local_fallback_preserves_m1_m5_and_no_bypass_leak(
    isolated_skill_env, monkeypatch
):
    cu_calls: List[str] = []
    monkeypatch.setattr(
        AutonomousComputerUseAgent,
        "execute_task",
        lambda self, goal, dry_run=False: (
            cu_calls.append(goal),
            {"action": "computer_use_agent", "status": "success", "goal": goal},
        )[1],
    )

    hub, llm, dispatched, local_calls = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True, with_runner=True
    )

    # Case 1: Proposal -> "local" falls through to local llm.plan WITHOUT re-proposing Ubuntu
    yt_prompt = "open YouTube and search for python projects and click a random video"
    p1 = hub.plan_or_execute(yt_prompt, dry_run=False, client_scope="local_desktop")
    assert p1["action"] == "ubuntu_offload_proposal"
    local_res = hub.plan_or_execute("local", dry_run=False, client_scope="local_desktop")
    assert local_res["action"] == "chat"
    assert yt_prompt in local_calls
    assert llm.pending_ubuntu_offload is None
    assert llm._bypass_ubuntu_proposal_once is False

    # Case 2: Proposal -> "local" on ComputerUseAgent prompt -> executes local ComputerUseAgent
    # AND does NOT leak _bypass_ubuntu_proposal_once to the next turn (Regression test for B3)
    cu_prompt = "open chrome and then youtube.com, search for lofi beats and click play"
    p2 = hub.plan_or_execute(cu_prompt, dry_run=False, client_scope="local_desktop")
    assert p2["action"] == "ubuntu_offload_proposal"
    cu_res = hub.plan_or_execute("local", dry_run=False, client_scope="local_desktop")
    assert cu_res["action"] == "computer_use_agent"
    assert cu_res["status"] == "success"
    assert cu_calls == [cu_prompt]
    assert llm._bypass_ubuntu_proposal_once is False

    # Next unrelated multi-step prompt MUST still propose Ubuntu!
    p3 = hub.plan_or_execute("open Discord and type hi", dry_run=False, client_scope="local_desktop")
    assert p3["action"] == "ubuntu_offload_proposal"
    assert p3["status"] == "awaiting_confirmation"

    # Case 3: Proposal -> "cancel" cancels cleanly without dispatching
    cancel_res = hub.plan_or_execute("cancel", dry_run=False, client_scope="local_desktop")
    assert cancel_res["status"] == "cancelled"
    assert llm.pending_ubuntu_offload is None
    assert dispatched == []


def test_m6_routing_teach_and_train_mode_ubuntu(isolated_skill_env):
    hub, llm, dispatched, _local_calls = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True
    )

    prompts = [
        (
            "teach Libra on Ubuntu to open YouTube and search for python projects",
            "open YouTube and search for python projects",
        ),
        (
            "train on Ubuntu: open YouTube and click a video",
            "open YouTube and click a video",
        ),
        (
            "practice opening YouTube on Ubuntu.",
            "opening YouTube",
        ),
        (
            "teach Libra to open YouTube and play music on Ubuntu!",
            "open YouTube and play music",
        ),
    ]
    for raw_prompt, expected_goal in prompts:
        res = hub.plan_or_execute(raw_prompt, dry_run=False, client_scope="local_desktop")
        assert res["action"] == "ubuntu_offload"
        assert res["status"] == "submitted"
        assert res.get("train_mode") is True
        assert dispatched[-1][0] == expected_goal
        assert dispatched[-1][1].get("train_mode") is True

    # Unconfigured Ubuntu returns status="unconfigured" cleanly
    hub_unconf, _llm_u, _disp_u, _loc_u = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=False
    )
    res_u = hub_unconf.plan_or_execute(
        "teach Libra on Ubuntu to open YouTube", dry_run=False, client_scope="local_desktop"
    )
    assert res_u["action"] == "ubuntu_offload"
    assert res_u["status"] == "unconfigured"

    # Legacy callback without train_mode parameter must NOT raise TypeError
    legacy_calls: List[str] = []

    def _legacy_cb(goal, pause_after_step=False, source_session_id="default", pre_approval_grant=None):
        legacy_calls.append(goal)
        return {"job_id": "legacy_1"}

    hub_leg, _llm_l, _disp_l, _loc_l = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True, custom_callback=_legacy_cb
    )
    res_l = hub_leg.plan_or_execute(
        "teach Libra on Ubuntu to open YouTube", dry_run=False, client_scope="local_desktop"
    )
    assert res_l["action"] == "ubuntu_offload"
    assert res_l["status"] == "submitted"
    assert legacy_calls == ["open YouTube"]


def test_m6_skill_chat_commands_list_and_forget_with_dry_run_safety(isolated_skill_env):
    _mem, sk_mem, _db_path, vault_dir = isolated_skill_env
    hub, _llm, _dispatched, _local_calls = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True
    )

    # 1. Empty state
    empty_res = hub.plan_or_execute(
        "what Ubuntu skills have you learned?", dry_run=False, client_scope="local_desktop"
    )
    assert empty_res["action"] == "ubuntu_skills_list"
    assert empty_res["status"] == "success"
    assert empty_res["skills"] == []
    assert "train mode" in empty_res["voice_response"].lower()

    # 2. Seed 2 skills into isolated sk_mem (assert Markdown lives under tmp_path vault, never assets/)
    yt_sk = sk_mem.save_skill(
        goal="open YouTube and search for python projects",
        title="YouTube Python Search",
        steps=[{"action": "click_mark", "target_label": "Search", "status": "success"}],
        success=True,
    )
    dc_sk = sk_mem.save_skill(
        goal="open Discord and check unread messages",
        title="Discord Check",
        steps=[{"action": "launch_app", "target_label": "Discord", "status": "success"}],
        success=True,
    )
    yt_md = Path(yt_sk["markdown_path"])
    assert yt_md.exists()
    assert str(vault_dir) in str(yt_md)

    # 3. List variants (including B4 phrasing)
    for q in (
        "what Ubuntu skills have you learned?",
        "list my Ubuntu skills",
        "what skills have you learned on Ubuntu?",
        "please list my Ubuntu skills",
    ):
        listed = hub.plan_or_execute(q, dry_run=False, client_scope="local_desktop")
        assert listed["action"] == "ubuntu_skills_list"
        assert len(listed["skills"]) == 2
        assert "YouTube Python Search" in listed["voice_response"]
        assert "Discord Check" in listed["voice_response"]

    # 4. Regression test for B1: dry_run=True MUST NOT mutate SQLite or unlink Markdown!
    dry_forget = hub.plan_or_execute(
        "forget the YouTube Ubuntu skill.", dry_run=True, client_scope="local_desktop"
    )
    assert dry_forget["action"] == "ubuntu_skill_delete"
    assert dry_forget["status"] == "dry_run"
    assert dry_forget["deleted"] is False
    assert dry_forget["would_delete"] is True
    assert len(sk_mem.list_skills()) == 2
    assert yt_md.exists()

    # 5. Live forget (including trailing period & "skill on Ubuntu" variant)
    live_forget = hub.plan_or_execute(
        "forget the YouTube skill on Ubuntu.", dry_run=False, client_scope="local_desktop"
    )
    assert live_forget["action"] == "ubuntu_skill_delete"
    assert live_forget["status"] == "deleted"
    assert live_forget["deleted"] is True
    assert not yt_md.exists()
    remaining = sk_mem.list_skills()
    assert len(remaining) == 1
    assert remaining[0]["slug"] == dc_sk["slug"]

    # 6. Missing skill
    miss = hub.plan_or_execute(
        "forget the nonexistent Ubuntu skill", dry_run=False, client_scope="local_desktop"
    )
    assert miss["action"] == "ubuntu_skill_delete"
    assert miss["status"] == "not_found"
    assert miss["deleted"] is False


def test_m6_f5_remote_web_isolation_blocks_all_ubuntu_routing_and_skills(isolated_skill_env):
    _mem, sk_mem, _db_path, _vault_dir = isolated_skill_env
    hub, llm, dispatched, _local_calls = _make_routing_hub(
        isolated_skill_env, ubuntu_configured=True
    )

    secret_sk = sk_mem.save_skill(
        goal="open YouTube secret admin dashboard",
        title="YouTube Secret Workflow",
        steps=[{"action": "click_mark", "target_label": "Admin", "status": "success"}],
        success=True,
    )

    blocked_prompts = [
        "what Ubuntu skills have you learned?",
        "list my Ubuntu skills",
        "forget the YouTube Ubuntu skill",
        "teach Libra on Ubuntu to open YouTube and search Python",
        "train on Ubuntu: open Discord and type hi",
        "on my Ubuntu server, open YouTube and search Python",
        "ubuntu status",
        "practice opening YouTube in ubuntu",
    ]

    for scope in ("remote_web", "guest"):
        for prompt in blocked_prompts:
            res = hub.plan_or_execute(prompt, dry_run=False, client_scope=scope)
            assert res["action"] == "sandboxed_blocked", f"Expected block for {scope}: {prompt}"
            assert res["status"] == "blocked"
            assert "YouTube Secret Workflow" not in str(res.get("voice_response") or "")
            assert dispatched == []

        # Non-Ubuntu multi-step prompt on remote_web MUST NEVER propose Ubuntu offload
        res_multi = hub.plan_or_execute(
            "open YouTube and search for python projects and click a random video",
            dry_run=False,
            client_scope=scope,
        )
        assert res_multi["action"] != "ubuntu_offload_proposal"
        assert llm.pending_ubuntu_offload is None

    # Secret skill must remain completely untouched after all remote_web / guest attempts
    assert sk_mem.get_skill(secret_sk["slug"]) is not None


# ---------------------------------------------------------------------------
# PART B: Offscreen Qt Desktop UI & RemoteNodeController (Tests 6–10)
# ---------------------------------------------------------------------------

def test_m6_controller_dependency_wiring_and_remote_frame_provider(qt_app, tmp_path):
    isolated_sk_mem = UbuntuSkillMemory(
        db_path=str(tmp_path / "wiring_skills.db"),
        vault_dir=str(tmp_path / "wiring_vault"),
    )
    mock_gui = MagicMock()
    mock_gui.is_remote = True
    mock_gui.capture_screenshot = MagicMock(name="capture_screenshot")

    mock_spatial = MagicMock()
    mock_model_mgr = MagicMock()
    mock_memory = MagicMock()
    mock_connectors = MagicMock()

    mock_llm = SimpleNamespace(
        gui_control=mock_gui,
        spatial=mock_spatial,
        model_mgr=mock_model_mgr,
        memory=mock_memory,
        connector_registry=mock_connectors,
        ubuntu_skill_memory=None,
        set_ubuntu_skill_memory=MagicMock(),
    )

    ctrl = _make_configured_controller(tmp_path, skill_memory=isolated_sk_mem)
    ctrl.attach_llm_provider(lambda: mock_llm)
    runner = ctrl.get_autonomous_runner()

    assert runner.spatial is mock_spatial
    assert runner.model_mgr is mock_model_mgr
    assert runner.skill_memory is isolated_sk_mem
    mock_spatial.set_remote_frame_provider.assert_called_with(mock_gui.capture_screenshot)
    mock_llm.set_ubuntu_skill_memory.assert_called_with(isolated_sk_mem)

    # Also verify Fix #8: if controller was NOT given an explicit skill_memory,
    # attach_llm_provider adopts pre-existing llm.ubuntu_skill_memory instead of overwriting it.
    preexisting_sk = UbuntuSkillMemory(
        db_path=str(tmp_path / "preexisting.db"),
        vault_dir=str(tmp_path / "preexisting_vault"),
    )
    mock_llm_pre = SimpleNamespace(
        gui_control=mock_gui,
        spatial=mock_spatial,
        model_mgr=mock_model_mgr,
        memory=mock_memory,
        connector_registry=mock_connectors,
        ubuntu_skill_memory=preexisting_sk,
        set_ubuntu_skill_memory=MagicMock(),
    )
    ctrl_auto = RemoteNodeController(project_root=str(tmp_path), auto_poll=False)
    ctrl_auto.attach_llm_provider(lambda: mock_llm_pre)
    assert ctrl_auto.get_skill_memory() is preexisting_sk
    mock_llm_pre.set_ubuntu_skill_memory.assert_not_called()


def test_m6_ui_train_mode_toggle_sync_and_submission(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)
    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    emitted: List[bool] = []
    ctrl.train_mode_changed.connect(lambda val: emitted.append(bool(val)))
    ctrl.submit_autonomous_task = MagicMock(return_value={"job_id": "job_train_1"})

    # Toggle Train Mode ON via UI checkbox
    view.train_mode_chk.setChecked(True)
    qt_app.processEvents()
    assert ctrl.is_train_mode() is True
    assert emitted == [True]

    # Submit task while Train Mode is ON -> passes train_mode=True
    view.task_input.setText("open YouTube and search Python projects")
    view.run_task_btn.click()
    qt_app.processEvents()
    ctrl.submit_autonomous_task.assert_called_with(
        "open YouTube and search Python projects",
        pause_after_step=False,
        async_call=True,
        train_mode=True,
    )

    # Toggle Train Mode OFF programmatically via controller -> UI checkbox syncs
    ctrl.set_train_mode(False)
    qt_app.processEvents()
    assert view.train_mode_chk.isChecked() is False

    # Submit another task while Train Mode is OFF -> omits train_mode (preserves M5 test_f24 contract!)
    view.task_input.setText("open Discord and type hi")
    view.pause_after_step_chk.setChecked(True)
    view.run_task_btn.click()
    qt_app.processEvents()
    ctrl.submit_autonomous_task.assert_called_with(
        "open Discord and type hi",
        pause_after_step=True,
        async_call=True,
    )


def test_m6_ui_step_verification_indicators_and_reflection_thought(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)
    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    # 1. no_change -> Retrying (no screen change) + reflection label
    ctrl.job_step_updated.emit(
        "job_1",
        {
            "step": 1,
            "action": "click_mark",
            "verification": "no_change",
            "reflection": "Missed search box; retrying mark [4]",
            "thought": "Click search",
        },
    )
    qt_app.processEvents()
    assert view.verification_pill.text() == "Retrying (no screen change)"
    assert "Missed search box" in view.reflection_label.text()
    assert view._verification_tone == "warn"

    # 2. verified -> Verified ✓
    ctrl.job_step_updated.emit(
        "job_1",
        {
            "step": 2,
            "action": "click_mark",
            "verification": "verified",
            "reflection": "",
            "thought": "Focused search box",
        },
    )
    qt_app.processEvents()
    assert view.verification_pill.text() == "Verified ✓"
    assert view._verification_tone == "ok"

    # Fix #3: Toggling theme while pill is "Verified ✓" MUST preserve text and "ok" tone!
    view.apply_theme("light")
    qt_app.processEvents()
    assert view.verification_pill.text() == "Verified ✓"
    assert view._verification_tone == "ok"

    # 3. error -> Step Error + retry_reason
    ctrl.job_step_updated.emit(
        "job_1",
        {
            "step": 3,
            "action": "type_text",
            "verification": "error",
            "status": "error",
            "retry_reason": "Input timeout",
        },
    )
    qt_app.processEvents()
    assert view.verification_pill.text() == "Step Error"
    assert "Input timeout" in view.reflection_label.text()
    assert view._verification_tone == "danger"

    # 4. Completion status mapping (Fix #6)
    ctrl.job_completed.emit({"status": "completed", "summary": "Done"})
    qt_app.processEvents()
    assert view.verification_pill.text() == "Completed ✓"
    assert view._verification_tone == "ok"

    ctrl.job_completed.emit({"status": "failed", "summary": "Crash"})
    qt_app.processEvents()
    assert view.verification_pill.text() == "Failed"
    assert view._verification_tone == "danger"

    ctrl.job_completed.emit({"status": "cancelled", "summary": "User cancelled"})
    qt_app.processEvents()
    assert view.verification_pill.text() == "Stopped"
    assert view._verification_tone == "danger"

    ctrl.job_completed.emit({"status": "needs_help", "summary": "Captcha"})
    qt_app.processEvents()
    assert view.verification_pill.text() == "Needs Attention"
    assert view._verification_tone == "warn"


def test_m6_ui_learned_skills_drawer_run_forget_and_save_last_run(qt_app, tmp_path):
    sk_mem = UbuntuSkillMemory(
        db_path=str(tmp_path / "drawer_skills.db"),
        vault_dir=str(tmp_path / "drawer_vault"),
    )
    seeded = sk_mem.save_skill(
        goal="Open YouTube and search Python projects",
        title="Open YouTube and search Python projects",
        steps=[
            {"action": "click_mark", "target_label": "Search Box", "status": "success"},
            {"action": "type_text", "target_label": "python projects", "status": "success"},
        ],
        success=True,
    )
    # Bump success_count to 3
    sk_mem.record_attempt(seeded["slug"], success=True)
    sk_mem.record_attempt(seeded["slug"], success=True)

    ctrl = _make_configured_controller(tmp_path, skill_memory=sk_mem)
    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    assert view.drawer_tabs.count() == 2
    assert view.drawer_tabs.tabText(1) == "Learned Skills"
    assert view.skills_count_lbl.text() == "1 skills"

    cards = view.skills_container.findChildren(QFrame, "SkillCard")
    assert len(cards) == 1
    card_labels = [lbl.text() for lbl in cards[0].findChildren(QLabel)]
    assert any("Open YouTube and search Python projects" in t for t in card_labels)
    assert any("3 wins" in t and "2 steps" in t for t in card_labels)
    # Fix #2: compact step summary present
    summary_lbl = cards[0].findChild(QLabel, "SkillStepSummary")
    assert summary_lbl is not None
    assert "Search Box" in summary_lbl.text()

    btns = {b.text(): b for b in cards[0].findChildren(QPushButton)}
    assert "Run Skill" in btns and "Forget" in btns

    # Click "Run Skill" -> invokes submit_autonomous_task with goal_pattern + matched_skill
    ctrl.submit_autonomous_task = MagicMock(return_value={"job_id": "job_replay_1"})
    btns["Run Skill"].click()
    qt_app.processEvents()
    ctrl.submit_autonomous_task.assert_called_once()
    args, kwargs = ctrl.submit_autonomous_task.call_args
    assert args[0] == "Open YouTube and search Python projects"
    assert kwargs["matched_skill"]["slug"] == seeded["slug"]
    assert view.verification_pill.text() == "Running"

    # Click "Forget" -> deletes skill and updates count to "0 skills"
    btns["Forget"].click()
    qt_app.processEvents()
    assert sk_mem.get_skill(seeded["slug"]) is None
    assert view.skills_count_lbl.text() == "0 skills"

    # Fix #5: save_last_run_as_skill() returns error when no completed run or 0 verified steps
    err_none = ctrl.save_last_run_as_skill()
    assert err_none["status"] == "error"

    ctrl._last_completed_outcome = {
        "goal": "Empty run",
        "status": "completed",
        "steps": [
            {"action": "click_mark", "target_label": "Miss", "status": "success", "verification": "no_change"}
        ],
    }
    err_zero = ctrl.save_last_run_as_skill()
    assert err_zero["status"] == "error"

    # Valid completed run with 2 verified steps + 1 no_change step -> saves 2 steps & writes Markdown under tmp_path
    ctrl._last_completed_outcome = {
        "goal": "Open GitHub and check notifications",
        "status": "completed",
        "train_mode": True,
        "steps": [
            {"action": "click_mark", "target_label": "Missed", "status": "success", "verification": "no_change"},
            {"action": "click_mark", "target_label": "Bell Icon", "status": "success", "verification": "verified"},
            {"action": "click_mark", "target_label": "Unread Tab", "status": "success", "verification": "verified"},
        ],
    }
    view.save_last_skill_btn.click()
    qt_app.processEvents()
    assert view.skills_count_lbl.text() == "1 skills"
    saved_list = sk_mem.list_skills()
    assert len(saved_list) == 1
    assert len(saved_list[0]["steps"]) == 2
    md_path = Path(saved_list[0]["markdown_path"])
    assert md_path.exists()
    assert str(tmp_path / "drawer_vault" / "ubuntu_skills") in str(md_path)


def test_m6_ui_preserves_zero_reload_and_obsidian_palette(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)
    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    # Initial online status loads vnc.html ONCE
    view._on_status_updated({"configured": True, "online": True, "host": "100.64.0.10", "port": 8790})
    qt_app.processEvents()
    assert len(view.novnc_view.urls_loaded) == 1

    # Toggling Train Mode, switching drawer tabs, and emitting job_step_updated MUST NOT reload noVNC
    view.train_mode_chk.setChecked(True)
    view.train_mode_chk.setChecked(False)
    view.drawer_tabs.setCurrentIndex(1)
    view.drawer_tabs.setCurrentIndex(0)
    ctrl.job_step_updated.emit(
        "job_2",
        {"step": 1, "action": "hover", "verification": "verified", "thought": "Hovered button"},
    )
    qt_app.processEvents()
    assert len(view.novnc_view.urls_loaded) == 1

    # Verify zero banned purple/neon-cyan hex codes in both dark and light themes
    for theme_name in ("dark", "light"):
        view.apply_theme(theme_name)
        qt_app.processEvents()
        all_qss = "\n".join(
            [
                view.styleSheet() or "",
                view.cmd_box.styleSheet() or "",
                view.approval_banner.styleSheet() or "",
                view.drawer_tabs.styleSheet() or "",
                view.verification_pill.styleSheet() or "",
                view.status_badge.styleSheet() or "",
            ]
        )
        assert not BANNED_HEX_RE.search(all_qss), f"Banned hex found in {theme_name} theme QSS!"
