"""Tests for GitHub bug-report deduplication and test-mode live API guard."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from core.memory import SemanticMemory
from web import server as web_server


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


@pytest.fixture
def bug_client(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "web_server": {
                    "host": "127.0.0.1",
                    "port": 8765,
                    "access_token": "test_host_tok_bug_dedup",
                    "admin_email": "host@example.com",
                    "allow_guest_trial": False,
                },
                "github": {
                    "enabled": True,
                    "repo": "example/LibraAi",
                    "token": "ghp_fake_token_for_unit_test",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(web_server, "PROJECT_ROOT", str(tmp_path))

    mem = SemanticMemory(db_path=":memory:")
    hub = MagicMock()
    hub.llm = MagicMock()
    hub.llm.memory = mem

    app = web_server.create_app(hub=hub, config_path=str(cfg_path))
    client = TestClient(app)
    headers = {"Authorization": "Bearer test_host_tok_bug_dedup"}
    return client, headers, tmp_path


def test_bug_filer_blocks_live_github_during_pytest_by_default(bug_client, monkeypatch):
    client, headers, _ = bug_client
    monkeypatch.delenv("LIBRA_ALLOW_LIVE_GITHUB_TEST", raising=False)
    # PYTEST_CURRENT_TEST is set automatically by pytest

    called = {"get": 0, "post": 0}

    class _FailIfCalledClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            called["get"] += 1
            raise AssertionError("Live GitHub GET should be blocked during pytest")

        async def post(self, *a, **kw):
            called["post"] += 1
            raise AssertionError("Live GitHub POST should be blocked during pytest")

    with patch.object(web_server.httpx, "AsyncClient", _FailIfCalledClient):
        resp = client.post(
            "/api/bugs",
            json={"category": "General", "description": "Kernel memory leak"},
            headers=headers,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["github_issue_number"] is None
    assert data["deduplicated"] is False
    assert called == {"get": 0, "post": 0}


def test_bug_filer_deduplicates_locally_and_against_open_github_issues(bug_client, monkeypatch):
    client, headers, _ = bug_client
    monkeypatch.setenv("LIBRA_ALLOW_LIVE_GITHUB_TEST", "1")

    remote_open_issues = []
    post_calls = []

    class _MockAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _FakeResponse(200, list(remote_open_issues))

        async def post(self, url, **kw):
            payload = kw.get("json", {})
            post_calls.append(payload)
            issue_num = 100 + len(post_calls)
            created = {
                "number": issue_num,
                "html_url": f"https://github.com/example/LibraAi/issues/{issue_num}",
                "title": payload.get("title"),
                "body": payload.get("body"),
            }
            remote_open_issues.append(created)
            return _FakeResponse(201, created)

    with patch.object(web_server.httpx, "AsyncClient", _MockAsyncClient):
        # 1. First report creates a new GitHub issue with embedded fingerprint
        r1 = client.post(
            "/api/bugs",
            json={"category": "UI/UX", "description": "Navigation button fails on 390px mobile viewport"},
            headers=headers,
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["github_issue_number"] == 101
        assert d1["deduplicated"] is False
        assert len(post_calls) == 1
        assert f"<!-- libra-bug-fingerprint: {d1['fingerprint']} -->" in post_calls[0]["body"]

        # 2. Repeat submission (even with extra whitespace/case) deduplicates locally without calling POST
        r2 = client.post(
            "/api/bugs",
            json={"category": "ui/ux", "description": "  Navigation button fails on   390px mobile viewport  "},
            headers=headers,
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["github_issue_number"] == 101
        assert d2["deduplicated"] is True
        assert len(post_calls) == 1

        # 3. Even if local bug_reports.json is cleared, remote GitHub open-issue check deduplicates it!
        reports_path = os.path.join(web_server.PROJECT_ROOT, "logs", "bug_reports.json")
        with open(reports_path, "w", encoding="utf-8") as f:
            json.dump([], f)

        r3 = client.post(
            "/api/bugs",
            json={"category": "UI/UX", "description": "Navigation button fails on 390px mobile viewport"},
            headers=headers,
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["github_issue_number"] == 101
        assert d3["deduplicated"] is True
        assert len(post_calls) == 1
