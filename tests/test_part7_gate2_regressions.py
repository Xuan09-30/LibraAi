"""
Gate 2 Empirical Challenger regression tests for uncovered boundary bugs in Parts 7.2-7.3.
"""

from __future__ import annotations

import os
import sys

from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from remote_node.executor_server import ExecutorBackend, create_app
from tools.remote_gui_control import RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _DummyBackend(ExecutorBackend):
    def __init__(self):
        super().__init__(display=":99")
        self.mouse_pos = (500, 500)

    def get_screen_size(self):
        return (1280, 720)

    def get_mouse_position(self):
        return self.mouse_pos

    def click(self, x=None, y=None, button="left", clicks=1, verify_change=True, move_duration=0.0, hover_delay=0.0):
        return {"status": "success", "action": "click", "x": x, "y": y, "button": button, "clicks": clicks}


def test_resolve_pointer_target_does_not_treat_string_false_at_current_as_true():
    obs = {
        "native_size": (1280, 720),
        "vision_size": (1280, 720),
        "vision_scale": 1.0,
        "marks": {1: {"mark_id": 1, "center_x": 300, "center_y": 200, "bbox": (280, 180, 40, 40), "name": "Search"}},
        "ocr_items": [],
    }
    res_no_coords = UbuntuAutonomousAgent._resolve_pointer_target("click", {"at_current": "false"}, obs)
    assert res_no_coords["resolved"] is False
    assert res_no_coords["coord_source"] == "unresolved"

    res_with_mark = UbuntuAutonomousAgent._resolve_pointer_target(
        "click",
        {"at_current": "false", "mark_id": 1},
        obs,
    )
    assert res_with_mark["resolved"] is True
    assert res_with_mark["coord_source"] == "mark_id"
    assert (res_with_mark["x"], res_with_mark["y"]) == (300, 200)


def test_server_and_client_reject_boolean_coordinates():
    token = "test-executor-token-1234567890"
    app = create_app(token=token, backend=_DummyBackend())
    tc = TestClient(app)

    resp = tc.post(
        "/click",
        content=b'{"x": true, "y": 10}',
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    assert resp.status_code in (400, 422), f"Expected 400/422 for boolean x, got {resp.status_code}: {resp.text}"

    class _Adapter:
        def request(self, method, url, json=None, params=None, headers=None, timeout=None):
            path = url.replace("http://127.0.0.1:8790", "")
            return tc.request(method, path, json=json, params=params, headers=headers)

    gui = RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": token},
        session=_Adapter(),
    )
    r_gui = gui.click(x=True, y=10)
    assert r_gui["status"] == "error"
