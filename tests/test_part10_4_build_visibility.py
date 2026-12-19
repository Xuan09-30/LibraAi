"""
Part 10.4 tests:
- get_client_build_string() returns semantic version + git branch@short_sha
- goal_started audit record includes client_build
- RemoteGUIControlAgent._headers() and RemoteTaskClient._headers() send X-Libra-Client-Build
- HTTP 400 missing_coordinates error from node appends the old-code branch/restart hint
- UI footer label in ui/gui.py uses get_client_build_string()
"""

from __future__ import annotations

import json
import os
import types

from PIL import Image

from core.remote_task_client import RemoteTaskClient
from core.version import LIBRA_VERSION, get_client_build_header, get_client_build_string, get_git_build_tag
from tools.remote_gui_control import RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


def test_version_helpers_include_branch_and_commit():
    import subprocess
    tag = get_git_build_tag()
    assert "@" in tag
    branch, sha = tag.rsplit("@", 1)
    expected_branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        text=True,
    ).strip()
    assert branch == expected_branch
    assert len(sha) >= 7

    build_str = get_client_build_string()
    assert f"v{LIBRA_VERSION}" in build_str
    assert tag in build_str


def test_goal_started_audit_includes_client_build(tmp_path):
    audit_path = tmp_path / "audit_build.jsonl"

    class _MinGUI:
        is_remote = False

        def set_active_job_id(self, _j):
            return None

        def get_active_window_title(self):
            return "Desktop"

        def list_windows(self):
            return []

        def capture_screenshot(self, **_kw):
            return Image.new("RGB", (640, 360), color=(20, 20, 20))

        def release_all_inputs(self):
            return {"status": "success"}

    class _MinSpatial:
        def compute_frame_dhash(self, _img):
            return "d0"

        def annotate_remote_screen(self, _img):
            return {
                "mark_dict": {},
                "ocr_items": [],
                "catalog_text": "(no UI elements detected)",
                "image_b64": "",
                "vision_scale": 1.0,
                "native_size": (640, 360),
                "vision_size": (640, 360),
            }

    agent = UbuntuAutonomousAgent(
        gui_control=_MinGUI(),
        spatial=_MinSpatial(),
        planner_fn=lambda ctx: {"thought": "Done", "action": "done", "summary": "ok"},
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    agent.run_goal("job_build_meta", "check screen", max_steps=2)

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    started = [ev for ev in audit if ev.get("event") == "goal_started"]
    assert len(started) == 1
    assert started[0]["client_build"] == get_client_build_string()


def test_client_headers_include_x_libra_client_build_and_http_400_hint():
    seen_headers: list = []

    class _Sess400:
        def request(self, method, url, headers=None, **_kw):
            seen_headers.append(dict(headers or {}))
            resp = types.SimpleNamespace()
            resp.status_code = 400
            resp.text = '{"error":"missing_coordinates","detail":"x and y coordinates are required"}'
            resp.json = lambda: {
                "error": "missing_coordinates",
                "detail": "x and y coordinates are required",
            }
            return resp

    expected_header = get_client_build_header()
    assert expected_header.encode("ascii")
    gui = RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": "t" * 20},
        session=_Sess400(),
    )
    assert gui._headers().get("X-Libra-Client-Build") == expected_header

    tc = RemoteTaskClient(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": "t" * 20},
    )
    assert tc._headers().get("X-Libra-Client-Build") == expected_header

    feed_events: list = []
    gui.on_action_callback = lambda ev: feed_events.append(ev)
    res = gui.click(x=100, y=100)
    assert res["status"] == "error"
    assert seen_headers[-1].get("X-Libra-Client-Build") == expected_header
    err_msg = res.get("error", "") or res.get("message", "") or (feed_events[-1].get("detail") if feed_events else "")
    assert "Libra Desktop may be running old code; check the branch and restart Libra Desktop." in err_msg


def test_ui_gui_footer_wires_get_client_build_string():
    gui_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ui", "gui.py"))
    src = open(gui_path, "r", encoding="utf-8").read()
    assert "get_client_build_string()" in src
