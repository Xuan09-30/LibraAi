import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.remote_task_client import RemoteTaskClient
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.services.remote_node_controller import RemoteNodeController


def _make_controller(tmp_path, llm_provider=None, autonomous_runner=None):
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        json.dumps(
            {
                "remote_executor": {
                    "enabled": True,
                    "host": "100.64.0.11",
                    "port": 8790,
                    "token": "libra-part8-2a-test-token",
                }
            }
        ),
        encoding="utf-8",
    )
    tc = RemoteTaskClient(project_root=str(tmp_path), db_path=None)
    return RemoteNodeController(
        project_root=str(tmp_path),
        llm_provider=llm_provider,
        task_client=tc,
        autonomous_runner=autonomous_runner,
        auto_poll=False,
    )


def test_runner_lazily_falls_back_when_llm_not_ready_and_rehydrates_later(tmp_path):
    """If LLM isn't ready yet, get_autonomous_runner builds lazy fallbacks and re-hydrates when LLM arrives."""
    fake_spatial_lazy = MagicMock(name="lazy_spatial")
    fake_mm_lazy = MagicMock(name="lazy_mm")
    fake_mm_lazy.plan_ubuntu_vision_step = MagicMock()

    state = {"llm": None}
    ctrl = _make_controller(tmp_path, llm_provider=lambda: state["llm"])

    with (
        patch("core.spatial.SpatialGroundingEngine", return_value=fake_spatial_lazy) as sp_cls,
        patch("core.model_manager.ModelManager", return_value=fake_mm_lazy) as mm_cls,
    ):
        r1 = ctrl.get_autonomous_runner()
        assert sp_cls.call_count == 1
        assert mm_cls.call_count == 1
        assert r1.spatial is fake_spatial_lazy
        assert r1.model_mgr is fake_mm_lazy
        assert ctrl._runner is r1

    # Simulate an incomplete cached runner (e.g. spatial missing) getting re-hydrated once LLM is ready
    r1.spatial = None
    real_spatial = MagicMock(name="real_spatial")
    real_mm = MagicMock(name="real_mm")
    real_mm.plan_ubuntu_vision_step = MagicMock()
    state["llm"] = SimpleNamespace(
        gui_control=None,
        spatial=real_spatial,
        model_mgr=real_mm,
        memory=None,
        connector_registry=None,
        ubuntu_skill_memory=None,
    )

    r2 = ctrl.get_autonomous_runner()
    assert r2 is r1
    assert r2.spatial is real_spatial
    assert r2.model_mgr is real_mm


def test_runner_without_spatial_or_model_mgr_is_never_cached_and_job_refused(tmp_path):
    """If spatial or model_mgr cannot be created, runner is never cached and submit_autonomous_task refuses cleanly."""
    ctrl = _make_controller(tmp_path, llm_provider=lambda: None)
    ctrl.task_client.create_job = MagicMock(side_effect=AssertionError("create_job must not be called"))

    with (
        patch("core.spatial.SpatialGroundingEngine", side_effect=RuntimeError("ocr down")),
        patch("core.model_manager.ModelManager", side_effect=RuntimeError("ollama down")),
    ):
        runner = ctrl.get_autonomous_runner()
        assert runner.spatial is None
        assert runner.model_mgr is None
        assert ctrl._runner is None  # Never cache incomplete runner

        res = ctrl.submit_autonomous_task("open web browser", async_call=False)
        assert res["status"] == "error"
        assert res["reason"] in ("no_planner_configured", "no_spatial_engine")
        assert "still loading" in res["error"].lower()
        assert ctrl.task_client.create_job.call_count == 0
        actions = ctrl.get_recent_actions()
        assert actions and actions[-1]["ok"] is False
        assert "still loading" in actions[-1]["detail"].lower()


def test_submit_refuses_when_only_spatial_is_missing(tmp_path):
    fake_mm = MagicMock()
    fake_mm.plan_ubuntu_vision_step = MagicMock()
    ctrl = _make_controller(
        tmp_path,
        llm_provider=lambda: SimpleNamespace(
            gui_control=None,
            spatial=None,
            model_mgr=fake_mm,
            memory=None,
            connector_registry=None,
            ubuntu_skill_memory=None,
        ),
    )
    ctrl.task_client.create_job = MagicMock(side_effect=AssertionError("create_job must not be called"))

    with patch("core.spatial.SpatialGroundingEngine", side_effect=RuntimeError("no spatial")):
        res = ctrl.submit_autonomous_task("open web browser", async_call=False)
        assert res["status"] == "error"
        assert res["reason"] == "no_spatial_engine"
        assert "no_spatial_engine" in res["missing"]
        assert ctrl._runner is None
        assert ctrl.task_client.create_job.call_count == 0


def test_agent_direct_reports_no_planner_configured_and_no_spatial_engine(tmp_path):
    fake_gui = MagicMock()
    fake_gui.is_remote = True
    fake_gui.get_active_window_title.return_value = "Desktop"
    fake_gui.list_windows.return_value = []
    fake_gui.capture_screenshot.return_value = MagicMock()

    agent = UbuntuAutonomousAgent(
        gui_control=fake_gui,
        spatial=None,
        model_mgr=None,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )
    obs = agent._observe()
    assert obs["observe_error"] == "no_spatial_engine"

    plan = agent._plan_next_step("open web browser", 1, [], obs, [])
    assert plan["action"] == "needs_help"
    assert plan["plan_failure_reason"] == "no_planner_configured"
    assert "no_planner_configured" in plan["summary"]
