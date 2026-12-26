"""Minimal registry hook for Project Libra's built-in tools."""

from tools.camera_tool import CameraSnapshotResult, CameraTool, handle_camera_query

BUILTIN_TOOLS = {
    "camera_snapshot": {
        "handler": handle_camera_query,
        "scopes": ("local_desktop",),
    }
}

__all__ = [
    "CameraTool",
    "CameraSnapshotResult",
    "handle_camera_query",
    "BUILTIN_TOOLS",
]
