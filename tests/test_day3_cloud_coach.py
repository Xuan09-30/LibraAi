"""
Day 3 mocked unit & integration tests for `core/cloud_coach.py` and the
failure-triggered CloudCoach hooks in `tools/ubuntu_autonomous_agent.py`.

Covers:
  1. Default `config.json` toggle (`cloud_coach.enabled == False`, `model == "gemini-3.8-flash"`).
  2. API key resolution precedence: OS keyring -> `config.local.json` -> `GEMINI_API_KEY`,
     placeholder rejection, and secret redaction from logs.
  3. Graceful offline fallback when disabled, missing key, quota error (429), or network error.
  4. `observe_and_coach` sending screenshot + recent steps to mocked `google-genai` client and
     stripping raw `x,y` coordinates.
  5. Permanent distillation into `vault/ubuntu_skills/<slug>.md` and `LESSONS.md`, strictly
     blocking CAPTCHA / "I'm not a robot" flows and raw pixel coordinates.
  6. `UbuntuAutonomousAgent` failure-only triggers:
       - Normal local success: CloudCoach NEVER called.
       - `needs_help` rescue -> hint injected into local planner -> completion distills playbook + lesson.
       - 2nd planner timeout (`timeout_2nd`) rescue -> hint injected -> recovery.
       - `loop_warning` -> hint injected into next step's `steering_instructions`.
       - Quota/network error during `needs_help` -> graceful fallback to normal `PAUSED` state.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import threading
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from PIL import Image

from core.cloud_coach import (
    CloudCoach,
    CoachHint,
    DEFAULT_COACH_MODEL,
    contains_captcha_content,
    resolve_gemini_api_key,
    sanitize_semantic_text,
)
from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _tiny_jpeg_b64() -> str:
    img = Image.new("RGB", (64, 48), color=(40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


class _FakeGenAIClient:
    def __init__(self, response_text: str = "", exc: Exception | None = None):
        self.calls: List[Dict[str, Any]] = []
        self._response_text = response_text
        self._exc = exc
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, *, model: str, contents: Any, **kwargs: Any):
        self.calls.append({"model": model, "contents": contents, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return SimpleNamespace(text=self._response_text)


# ---------------------------------------------------------------------------
# 1. Config & Key Resolution
# ---------------------------------------------------------------------------


def test_config_json_has_cloud_coach_disabled_by_default():
    with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    assert "cloud_coach" in cfg
    assert cfg["cloud_coach"]["enabled"] is False
    assert cfg["cloud_coach"]["backend"] == "vertexai"
    assert cfg["cloud_coach"]["model"] == "gemini-3.8-flash"
    assert cfg["cloud_coach"]["project"] == ""
    assert cfg["cloud_coach"]["location"] == "global"
    assert cfg["cloud_coach"]["credentials_path"] == ""


def test_resolve_gemini_api_key_precedence_and_placeholder_rejection(tmp_path, monkeypatch):
    local_cfg = tmp_path / "config.local.json"
    local_cfg.write_text(
        json.dumps({"cloud_coach": {"api_key": "local-secret-key"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "env-secret-key")

    # 1. Keyring wins over config.local.json and env
    with patch("core.cloud_coach.get_secret", return_value="keyring-secret-key"):
        assert resolve_gemini_api_key(project_root=str(tmp_path)) == "keyring-secret-key"

    # 2. Falls back to config.local.json when keyring returns None
    with patch("core.cloud_coach.get_secret", return_value=None):
        assert resolve_gemini_api_key(project_root=str(tmp_path)) == "local-secret-key"

    # 3. Placeholder in config.local.json is ignored -> falls back to GEMINI_API_KEY env var
    local_cfg.write_text(
        json.dumps({"cloud_coach": {"api_key": "YOUR_GEMINI_API_KEY"}}),
        encoding="utf-8",
    )
    with patch("core.cloud_coach.get_secret", return_value=None):
        assert resolve_gemini_api_key(project_root=str(tmp_path)) == "env-secret-key"

    # 4. Missing everywhere -> None
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("core.cloud_coach.get_secret", return_value=None):
        assert resolve_gemini_api_key(project_root=str(tmp_path)) is None


# ---------------------------------------------------------------------------
# 2. CloudCoach Observe & Graceful Offline Fallbacks
# ---------------------------------------------------------------------------


def test_cloud_coach_disabled_never_calls_sdk(tmp_path):
    factory = MagicMock()
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": False}},
        client_factory=factory,
    )
    res = coach.observe_and_coach(goal="open settings", trigger="needs_help")
    assert res.ok is False
    assert res.reason == "disabled"
    factory.assert_not_called()


def test_cloud_coach_missing_key_falls_back_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    factory = MagicMock()
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=factory,
    )
    with patch("core.cloud_coach.get_secret", return_value=None):
        res = coach.observe_and_coach(goal="open settings", trigger="needs_help")
    assert res.ok is False
    assert res.reason == "missing_api_key"
    factory.assert_not_called()


def test_cloud_coach_quota_error_falls_back_and_never_logs_key(tmp_path, caplog):
    secret = "AIzaSySUPER_SECRET_TEST_KEY_999"
    fake_client = _FakeGenAIClient(exc=RuntimeError(f"429 RESOURCE_EXHAUSTED for key {secret}"))
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True, "model": "gemini-3.8-flash"}},
        client_factory=lambda _k: fake_client,
    )
    with patch("core.cloud_coach.get_secret", return_value=secret), caplog.at_level(logging.WARNING):
        res = coach.observe_and_coach(goal="open settings", trigger="timeout_2nd")

    assert res.ok is False
    assert res.reason == "quota_exceeded"
    assert secret not in caplog.text


def test_cloud_coach_observe_sends_screenshot_and_strips_raw_coords(tmp_path):
    payload_resp = json.dumps({
        "diagnosis": "Search box was unfocused at (478, 157)",
        "hint": "Focus the YouTube search input using mark label Search at (478, 157) then press Enter",
        "lesson_rule": "Always click the Search input before typing instead of clicking x=478 y=157",
        "playbook_steps": [
            "Click element 'Search' @ (478, 157)",
            "Type query into search box and press Enter",
        ],
    })
    fake_client = _FakeGenAIClient(response_text=payload_resp)
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
    )
    with patch("core.cloud_coach.get_secret", return_value="test-key"):
        res = coach.observe_and_coach(
            goal="search youtube for lo-fi",
            trigger="loop_warning",
            screenshot_b64=_tiny_jpeg_b64(),
            active_window="YouTube - Google Chrome",
            recent_steps=[{"step": 1, "action": "click", "args": {"x": 100, "y": 200, "text": "secret"}}],
        )

    assert res.ok is True
    assert res.model == DEFAULT_COACH_MODEL
    assert len(fake_client.calls) == 1
    assert fake_client.calls[0]["model"] == "gemini-3.8-flash"
    # Screenshot part attached alongside prompt
    assert len(fake_client.calls[0]["contents"]) == 2
    # Raw coordinates stripped
    assert "478" not in res.hint
    assert "157" not in res.hint
    assert "x=478" not in res.lesson_rule
    assert all("478" not in st for st in res.playbook_steps)
    # Sensitive text and raw x,y omitted from context sent to Gemini
    sent_prompt = fake_client.calls[0]["contents"][0]
    assert "secret" not in sent_prompt


def test_cloud_coach_vertexai_loads_service_account_and_calls_genai(tmp_path):
    sa_file = tmp_path / "assets" / "vertex_sa.json"
    sa_file.parent.mkdir(parents=True, exist_ok=True)
    sa_file.write_text("{}", encoding="utf-8")

    fake_creds = object()
    fake_client = _FakeGenAIClient(
        response_text=json.dumps({
            "diagnosis": "Window was unfocused",
            "hint": "Focus Chrome window before typing",
            "lesson_rule": "Ensure browser window is focused before typing",
        })
    )

    coach = CloudCoach(
        project_root=str(tmp_path),
        config={
            "cloud_coach": {
                "enabled": True,
                "backend": "vertexai",
                "model": "gemini-3.8-flash",
                "project": "libra-515116",
                "location": "global",
                "credentials_path": "assets/vertex_sa.json",
            }
        },
    )

    with patch(
        "google.oauth2.service_account.Credentials.from_service_account_file",
        return_value=fake_creds,
    ) as mock_sa, patch(
        "google.genai.Client",
        return_value=fake_client,
    ) as mock_client_cls:
        res = coach.observe_and_coach(
            goal="open web browser",
            trigger="needs_help",
            screenshot_b64=_tiny_jpeg_b64(),
        )

    assert res.ok is True
    assert res.hint == "Focus Chrome window before typing"
    mock_sa.assert_called_once_with(
        str(sa_file),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    mock_client_cls.assert_called_once_with(
        vertexai=True,
        project="libra-515116",
        location="global",
        credentials=fake_creds,
    )
    assert len(fake_client.calls) == 1
    assert fake_client.calls[0]["model"] == "gemini-3.8-flash"


def test_cloud_coach_vertexai_missing_credentials_and_project_fall_back(tmp_path):
    coach_missing_proj = CloudCoach(
        project_root=str(tmp_path),
        config={
            "cloud_coach": {
                "enabled": True,
                "backend": "vertexai",
                "project": "",
                "location": "global",
                "credentials_path": "assets/vertex_sa.json",
            }
        },
    )
    r1 = coach_missing_proj.observe_and_coach(goal="open settings", trigger="needs_help")
    assert r1.ok is False
    assert r1.reason == "missing_project"

    coach_missing_file = CloudCoach(
        project_root=str(tmp_path),
        config={
            "cloud_coach": {
                "enabled": True,
                "backend": "vertexai",
                "project": "libra-515116",
                "location": "global",
                "credentials_path": "assets/does_not_exist.json",
            }
        },
    )
    r2 = coach_missing_file.observe_and_coach(goal="open settings", trigger="needs_help")
    assert r2.ok is False
    assert r2.reason == "missing_credentials"


# ---------------------------------------------------------------------------
# 3. Permanent Distillation Guardrails (CAPTCHA & Coordinate Blocking)
# ---------------------------------------------------------------------------


def test_distill_blocks_captcha_and_im_not_a_robot(tmp_path):
    vault = tmp_path / "vault" / "ubuntu_skills"
    lessons = tmp_path / "LESSONS.md"
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        vault_dir=str(vault),
        lessons_path=str(lessons),
    )

    assert contains_captcha_content("Click I'm not a robot checkbox") is True
    assert contains_captcha_content("solve reCAPTCHA challenge") is True
    assert sanitize_semantic_text("Click Search @ (478, 157) x=10 y=20") == "Click Search"

    res = coach.distill_success(
        goal="click I'm not a robot checkbox on website",
        steps=[{"action": "click_mark", "status": "success", "target_label": "I'm not a robot"}],
        coach_notes=[{"hint": "Click the checkbox", "lesson_rule": "Verify human"}],
    )
    assert res.written is False
    assert res.blocked_reason == "captcha_blocked"
    assert not vault.exists()
    assert not lessons.exists()


def test_distill_writes_semantic_playbook_and_deduplicated_lesson(tmp_path):
    vault = tmp_path / "vault" / "ubuntu_skills"
    lessons = tmp_path / "LESSONS.md"
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        vault_dir=str(vault),
        lessons_path=str(lessons),
    )

    notes = [{
        "diagnosis": "Repeated click on unfocused toolbar @ (570, 246)",
        "hint": "Use Ctrl+L to focus address bar",
        "lesson_rule": "Press Ctrl+L to focus Chrome address bar instead of clicking (570, 246)",
        "playbook_steps": [
            "Open Google Chrome",
            "Press hotkey Ctrl+L to focus address bar @ (200, 80)",
        ],
    }]

    res1 = coach.distill_success(goal="open github in chrome", steps=[], coach_notes=notes)
    assert res1.written is True
    assert os.path.isfile(res1.playbook_path)
    assert os.path.isfile(res1.lessons_path)

    pb_text = open(res1.playbook_path, "r", encoding="utf-8").read()
    assert "semantic-only" in pb_text
    assert "(200, 80)" not in pb_text
    assert "570" not in pb_text

    lessons_text = open(res1.lessons_path, "r", encoding="utf-8").read()
    assert "(570, 246)" not in lessons_text
    assert "Ctrl+L" in lessons_text

    # Calling again deduplicates LESSONS.md
    coach.distill_success(goal="open github in chrome", steps=[], coach_notes=notes)
    lessons_lines = [ln for ln in open(res1.lessons_path, "r", encoding="utf-8").read().splitlines() if ln.strip()]
    assert len(lessons_lines) == 1


# ---------------------------------------------------------------------------
# 4. UbuntuAutonomousAgent Failure-Only Integration Tests
# ---------------------------------------------------------------------------


class _BrowserGUI:
    is_remote = False

    def __init__(self):
        self.phase = "desktop"
        self.actions: List[str] = []

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return "New Tab - Google Chrome" if self.phase == "browser" else "Desktop"

    def list_windows(self) -> List[Dict[str, Any]]:
        if self.phase == "browser":
            return [{"id": "0x2", "title": "New Tab - Google Chrome", "wm_class": "google-chrome", "active": True}]
        return [{"id": "0x1", "title": "Desktop", "wm_class": "xfdesktop", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        col = (210, 220, 235) if self.phase == "browser" else (25, 25, 35)
        return Image.new("RGB", (640, 360), color=col)

    def launch_app(self, app: str, **_kw) -> Dict[str, Any]:
        self.actions.append(f"launch:{app}")
        self.phase = "browser"
        return {"status": "success", "app": app}

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.actions.append(f"click:{x},{y}")
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _BrowserSpatial:
    def __init__(self, gui: _BrowserGUI):
        self.gui = gui
        self._n = 0

    def compute_frame_dhash(self, _img) -> str:
        return f"dh_{self.gui.phase}_{self._n}"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        self._n += 1
        return {
            "mark_dict": {
                1: {"name": "Web Browser", "type": "icon", "center_x": 100, "center_y": 100, "bbox": [80, 80, 40, 40]},
            },
            "ocr_items": [{"text": "Chrome" if self.gui.phase == "browser" else "Desktop"}],
            "catalog_text": "[1] Web Browser (icon) @ (100,100)",
            "image_b64": _tiny_jpeg_b64(),
            "vision_scale": 1.0,
            "native_size": (640, 360),
            "vision_size": (640, 360),
        }


def test_agent_never_calls_cloud_coach_on_local_success(tmp_path):
    gui = _BrowserGUI()
    spatial = _BrowserSpatial(gui)
    fake_client = _FakeGenAIClient(response_text='{"hint": "unused"}')
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
        vault_dir=str(tmp_path / "vault"),
        lessons_path=str(tmp_path / "LESSONS.md"),
    )

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        cloud_coach=coach,
        planner_fn=lambda ctx: {"thought": "Launch chrome", "action": "launch_app", "args": {"app": "chrome"}},
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_local_ok.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("core.cloud_coach.get_secret", return_value="test-key"):
        res = agent.run_goal("job_local_ok", "open web browser", max_steps=4)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(fake_client.calls) == 0


def test_agent_calls_cloud_coach_on_needs_help_and_distills_on_success(tmp_path):
    gui = _BrowserGUI()
    spatial = _BrowserSpatial(gui)
    vault = tmp_path / "vault" / "ubuntu_skills"
    lessons = tmp_path / "LESSONS.md"

    coach_reply = json.dumps({
        "diagnosis": "Desktop icon click was ignored",
        "hint": "Use launch_app with chrome instead of clicking icon",
        "lesson_rule": "Prefer launch_app chrome when desktop browser icon does not respond",
        "playbook_steps": ["Launch app chrome directly"],
    })
    fake_client = _FakeGenAIClient(response_text=coach_reply)
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
        vault_dir=str(vault),
        lessons_path=str(lessons),
    )

    seen_steering: List[List[str]] = []

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_steering.append(list(ctx.get("steering_instructions") or []))
        if ctx["step"] == 1:
            return {"thought": "Stuck on desktop", "action": "needs_help", "summary": "Cannot find browser"}
        # Step 2 receives Cloud Coach hint and succeeds locally
        return {"thought": "Launch chrome per coach hint", "action": "launch_app", "args": {"app": "chrome"}}

    audit_path = tmp_path / "audit_rescue.jsonl"
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        cloud_coach=coach,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("core.cloud_coach.get_secret", return_value="test-key"):
        res = agent.run_goal("job_rescue", "open web browser", max_steps=5)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(fake_client.calls) == 1
    assert any("launch_app" in s for s in seen_steering[1])
    assert res["cloud_coach_distilled"]["written"] is True
    assert os.path.isfile(res["cloud_coach_distilled"]["playbook_path"])
    assert os.path.isfile(res["cloud_coach_distilled"]["lessons_path"])


def test_agent_calls_cloud_coach_on_second_planner_timeout(tmp_path):
    gui = _BrowserGUI()
    spatial = _BrowserSpatial(gui)
    fake_client = _FakeGenAIClient(
        response_text=json.dumps({
            "diagnosis": "Local VLM timed out twice",
            "hint": "Launch chrome directly via launch_app",
            "lesson_rule": "Use launch_app chrome on repeated VLM timeouts",
        })
    )
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
        vault_dir=str(tmp_path / "vault"),
        lessons_path=str(tmp_path / "LESSONS.md"),
    )

    class _TimeoutTwiceThenRecoverMM:
        def __init__(self):
            self.calls = 0
            self.last_failure_reason = ""
            self.last_failure_detail = ""
            self.received_steering: List[List[str]] = []

        def plan_ubuntu_vision_step(self, goal: str, **kwargs: Any):
            self.calls += 1
            self.received_steering.append(list(kwargs.get("steering_instructions") or []))
            if self.calls <= 2:
                self.last_failure_reason = "timeout"
                self.last_failure_detail = "ReadTimeout"
                return None
            return {"thought": "Launch chrome", "action": "launch_app", "args": {"app": "chrome"}}

    mm = _TimeoutTwiceThenRecoverMM()
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=mm,
        cloud_coach=coach,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit_timeout2.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("core.cloud_coach.get_secret", return_value="test-key"):
        res = agent.run_goal("job_timeout2", "open web browser", max_steps=6)

    assert res["status"] == JobStatus.COMPLETED.value
    assert mm.calls == 3
    assert len(fake_client.calls) == 1
    assert any("Cloud Coach Hint" in s for s in mm.received_steering[2])


def test_agent_calls_cloud_coach_on_loop_warning(tmp_path):
    gui = _BrowserGUI()
    spatial = _BrowserSpatial(gui)
    fake_client = _FakeGenAIClient(
        response_text=json.dumps({
            "diagnosis": "Repeating click on Web Browser icon",
            "hint": "Stop clicking icon and call launch_app chrome",
            "lesson_rule": "Switch to launch_app when repeated icon clicks fail",
        })
    )
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
        vault_dir=str(tmp_path / "vault"),
        lessons_path=str(tmp_path / "LESSONS.md"),
    )

    seen_hints: List[str] = []

    def _loop_then_fix_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        steer = ctx.get("steering_instructions") or []
        for s in steer:
            if "Cloud Coach Hint" in s:
                seen_hints.append(s)
                return {"thought": "Follow coach hint", "action": "launch_app", "args": {"app": "chrome"}}
        # Repeat same click 3 times to trigger loop_warning
        return {"thought": "Click browser icon", "action": "click", "args": {"x": 100, "y": 100, "target_label": "Web Browser"}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        cloud_coach=coach,
        planner_fn=_loop_then_fix_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_loop.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("core.cloud_coach.get_secret", return_value="test-key"):
        res = agent.run_goal("job_loop_coach", "open web browser", max_steps=8)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(fake_client.calls) == 1
    assert len(seen_hints) == 1


def test_agent_graceful_fallback_when_cloud_coach_errors(tmp_path):
    gui = _BrowserGUI()
    spatial = _BrowserSpatial(gui)
    fake_client = _FakeGenAIClient(exc=RuntimeError("429 quota exceeded"))
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": True}},
        client_factory=lambda _k: fake_client,
    )

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        cloud_coach=coach,
        planner_fn=lambda ctx: {"thought": "Stuck", "action": "needs_help", "summary": "Need human help"},
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_err_fallback.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    paused_evt = threading.Event()
    result_box: Dict[str, Any] = {}

    def _on_step(_jid, rec):
        if rec.get("action") == "needs_help":
            paused_evt.set()

    def _run():
        with patch("core.cloud_coach.get_secret", return_value="test-key"):
            result_box["out"] = agent.run_goal("job_fallback", "open web browser", max_steps=4, on_step_callback=_on_step)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert paused_evt.wait(timeout=3.0)
    st = agent.get_job_state("job_fallback")
    assert st is not None
    assert st["status"] == JobStatus.PAUSED.value
    agent.cancel("job_fallback")
    t.join(timeout=2.0)
    assert result_box["out"]["status"] == JobStatus.CANCELLED.value
