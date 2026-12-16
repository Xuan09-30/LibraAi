"""
Project Libra Version & Build Metadata.
Central source of truth for Project Libra's semantic version and reload tracking.
"""

import os
import subprocess
from functools import lru_cache
from typing import Optional

LIBRA_VERSION = "10.2.0"
LIBRA_CODENAME = "Argon-RemoteWeb"
BUILD_DATE = "2026-10-22"

_DEFAULT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def get_full_version_string(reload_count: int = 0) -> str:
    """Return formatted version string with reload revision if applicable."""
    if reload_count > 0:
        return f"v{LIBRA_VERSION}-r{reload_count}"
    return f"v{LIBRA_VERSION}"


@lru_cache(maxsize=4)
def _cached_git_build_tag(repo_root: str) -> str:
    try:
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
        if branch and sha:
            return f"{branch}@{sha}"
    except Exception:
        pass

    # Fallback: read .git/HEAD directly if git binary is unavailable
    try:
        git_dir = os.path.join(repo_root, ".git")
        head_path = os.path.join(git_dir, "HEAD")
        if os.path.isfile(head_path):
            raw_head = open(head_path, "r", encoding="utf-8", errors="ignore").read().strip()
            if raw_head.startswith("ref:"):
                ref_rel = raw_head.split(":", 1)[1].strip()
                branch = ref_rel.split("/")[-1] if "/" in ref_rel else ref_rel
                if ref_rel.startswith("refs/heads/"):
                    branch = ref_rel[len("refs/heads/"):]
                ref_file = os.path.join(git_dir, *ref_rel.split("/"))
                sha = ""
                if os.path.isfile(ref_file):
                    sha = open(ref_file, "r", encoding="utf-8", errors="ignore").read().strip()[:7]
                return f"{branch}@{sha}" if sha else branch
            if raw_head:
                return f"detached@{raw_head[:7]}"
    except Exception:
        pass
    return "unknown"


def get_git_build_tag(project_root: Optional[str] = None) -> str:
    """Returns `<branch>@<short_sha>` for the active repository root."""
    root = os.path.abspath(project_root) if project_root else _DEFAULT_ROOT
    return _cached_git_build_tag(root)


def get_client_build_string(reload_count: int = 0, project_root: Optional[str] = None) -> str:
    """Returns full client build identifier, e.g. `v10.2.0 · fix/ubuntu-executor-vlm-pipeline@4fbaf85`."""
    ver = get_full_version_string(reload_count)
    tag = get_git_build_tag(project_root=project_root)
    if tag and tag != "unknown":
        return f"{ver} · {tag}"
    return ver


def get_client_build_header(reload_count: int = 0, project_root: Optional[str] = None) -> str:
    """Returns a pure-ASCII HTTP-safe client build header value, e.g. `v10.2.0 (branch@sha)`."""
    ver = get_full_version_string(reload_count)
    tag = get_git_build_tag(project_root=project_root)
    if tag and tag != "unknown":
        val = f"{ver} ({tag})"
    else:
        val = ver
    return val.encode("ascii", errors="ignore").decode("ascii")
