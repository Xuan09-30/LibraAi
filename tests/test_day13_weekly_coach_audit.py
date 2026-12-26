"""
Day 13 unit & integration tests for `scripts/weekly_coach_audit.py`.

Covers:
  1. JSONL parsing (skipping blank and malformed lines gracefully) & `--days` date filtering.
  2. Failure event selection (`loop_warning`, `needs_help`, `repeat_after_success_blocked`,
     `emergency_stop`, `plan_failure_reason`, `status` error/no_change, `verification`
     error/no_change/unverified, `goal_completed` with `verified=False`) & pattern clustering.
  3. Secret redaction (`Bearer`, `AIza...`, `ghp_`/`gho_`/`ghu_`, `sk-...`, `password`/`token`/
     `secret`/`api_key`), raw `x,y` coordinate stripping (`resolved_x`, `resolved_y`,
     `node_cursor`, `x`, `y`, `x1`, `y1`, `x2`, `y2`, inline coords), and CAPTCHA exclusion.
  4. Mocked Gemini proposal parsing (lesson rules + report-only semantic playbooks) and
     outbound prompt hygiene verification.
  5. Dry-run vs `--apply` deduplication against `LESSONS.md` (ignoring timestamp suffix) and
     confirming `assets/vault/ubuntu_skills/` is NEVER touched.
  6. Graceful `exit 0` fallback on `--offline`, disabled `CloudCoach`, missing credentials,
     Gemini quota error (`429 RESOURCE_EXHAUSTED`), and missing log file.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

from scripts import weekly_coach_audit as wca


class _FakeGeminiClient:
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


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path, entries: List[Any]) -> None:
    lines: List[str] = []
    for item in entries:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(json.dumps(item))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. JSONL Parsing & Date Window Filtering
# ---------------------------------------------------------------------------


def test_parse_audit_jsonl_skips_blank_and_malformed_lines(tmp_path):
    log_file = tmp_path / "audit.jsonl"
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    _write_jsonl(
        log_file,
        [
            "",
            "   ",
            "{not valid json",
            '["a json array instead of dict"]',
            {"timestamp": _iso(now - timedelta(hours=2)), "event": "goal_started", "job_id": "j1", "goal": "Open YouTube"},
            {"timestamp": _iso(now - timedelta(hours=1)), "event": "loop_warning", "job_id": "j1", "action": "click_mark"},
        ],
    )

    records, total_lines, malformed, missing = wca.parse_audit_jsonl(str(log_file))
    assert missing is False
    assert total_lines == 4
    assert malformed == 2
    assert len(records) == 2

    analysis = wca.analyze_audit_records(records, days=7, now=now)
    assert analysis["total_jobs"] == 1
    assert analysis["failed_jobs"] == 1
    assert analysis["failure_events"] == 1
    assert len(analysis["patterns"]) == 1
    assert analysis["patterns"][0].goal == "Open YouTube"
    assert analysis["patterns"][0].failure_kind == "loop_warning"


def test_days_window_filtering_and_failure_classification(tmp_path):
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    log_file = tmp_path / "audit.jsonl"

    entries = [
        # Outside 7-day window (10 days ago) — must be ignored for failure counts
        {"timestamp": _iso(now - timedelta(days=10)), "event": "goal_started", "job_id": "j_old", "goal": "Old failure"},
        {"timestamp": _iso(now - timedelta(days=10)), "event": "needs_help", "job_id": "j_old", "summary": "Timed out"},
        # Started 8 days ago, failed 2 days ago — goal resolves via job_id, failure counted in window
        {"timestamp": _iso(now - timedelta(days=8)), "event": "goal_started", "job_id": "j_cross", "goal": "Search docs"},
        {"timestamp": _iso(now - timedelta(days=2)), "event": "step", "job_id": "j_cross", "action": "click_mark", "plan_failure_reason": "timeout"},
        # All failure triggers inside window
        {"timestamp": _iso(now - timedelta(days=1)), "event": "goal_started", "job_id": "j_recent", "goal": "Open portal"},
        {"timestamp": _iso(now - timedelta(days=1)), "event": "repeat_after_success_blocked", "job_id": "j_recent", "action": "click"},
        {"timestamp": _iso(now - timedelta(days=1)), "event": "emergency_stop", "job_id": "j_recent"},
        {"timestamp": _iso(now - timedelta(days=1)), "event": "step", "job_id": "j_recent", "action": "type_text", "status": "no_change", "verification": "no_change"},
        {"timestamp": _iso(now - timedelta(days=1)), "event": "goal_completed", "job_id": "j_recent", "verified": False, "verification": "unverified"},
        # Pure success inside window — NOT a failure
        {"timestamp": _iso(now - timedelta(hours=4)), "event": "goal_started", "job_id": "j_ok", "goal": "Open calculator"},
        {"timestamp": _iso(now - timedelta(hours=4)), "event": "step", "job_id": "j_ok", "action": "launch_app", "status": "success", "verification": "verified"},
        {"timestamp": _iso(now - timedelta(hours=4)), "event": "goal_completed", "job_id": "j_ok", "verified": True, "verification": "verified"},
    ]
    _write_jsonl(log_file, entries)

    records, _, _, _ = wca.parse_audit_jsonl(str(log_file))
    analysis = wca.analyze_audit_records(records, days=7, now=now)

    assert analysis["total_jobs"] == 3  # j_cross, j_recent, j_ok
    assert analysis["failed_jobs"] == 2  # j_cross, j_recent
    assert analysis["failure_events"] == 5
    kinds = {p.failure_kind for p in analysis["patterns"]}
    assert {"timeout", "repeat_after_success_blocked", "emergency_stop", "no_change", "unverified_completion"} <= kinds
    assert all(p.goal != "Old failure" for p in analysis["patterns"])
    assert all(p.goal != "Open calculator" for p in analysis["patterns"])


# ---------------------------------------------------------------------------
# 2. Sanitization: Secrets, Raw Coordinates, and CAPTCHA Exclusion
# ---------------------------------------------------------------------------


def test_sanitization_redacts_secrets_strips_coords_and_excludes_captcha(tmp_path):
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    log_file = tmp_path / "audit.jsonl"

    secrets = [
        "Bearer eyJhbGciOiJIUzI1NiJ9.supersecret",
        "AIzaSyD-TestSecretKey12345678",
        "ghp_SuperSecretGitHubToken12345",
        "gho_AnotherGitHubOAuthToken999",
        "ghu_UserGitHubToken888777",
        "sk-proj-OpenAISecretKey9876543",
        "my_db_pw_999",
        "secret_api_val_777",
    ]

    entries = [
        {
            "timestamp": _iso(now - timedelta(hours=3)),
            "event": "goal_started",
            "job_id": "j_sec",
            "goal": f"Login with Bearer eyJhbGciOiJIUzI1NiJ9.supersecret and password=my_db_pw_999 at (478, 157)",
        },
        {
            "timestamp": _iso(now - timedelta(hours=2)),
            "event": "step",
            "job_id": "j_sec",
            "action": "click_mark",
            "status": "error",
            "verification": "error",
            "resolved_x": 478,
            "resolved_y": 157,
            "node_cursor": {"x": 478, "y": 157},
            "args": {
                "x": 478,
                "y": 157,
                "x1": 10,
                "y1": 20,
                "x2": 300,
                "y2": 400,
                "token": "ghp_SuperSecretGitHubToken12345",
                "api_key": "AIzaSyD-TestSecretKey12345678",
                "secret": "secret_api_val_777",
                "target_label": "Submit gho_AnotherGitHubOAuthToken999 ghu_UserGitHubToken888777 sk-proj-OpenAISecretKey9876543 @ (512, 640)",
            },
            "retry_reason": "Button click missed at x=512 y=640 with api_key=secret_api_val_777",
        },
        # CAPTCHA flow — must be completely excluded
        {
            "timestamp": _iso(now - timedelta(hours=1)),
            "event": "goal_started",
            "job_id": "j_cap",
            "goal": "Click I'm not a robot reCAPTCHA checkbox",
        },
        {
            "timestamp": _iso(now - timedelta(hours=1)),
            "event": "needs_help",
            "job_id": "j_cap",
            "summary": "Blocked by human verification captcha challenge",
        },
    ]
    _write_jsonl(log_file, entries)

    report_path = tmp_path / "report.md"
    result = wca.run_weekly_audit(
        days=7,
        log_path=str(log_file),
        lessons_path=str(tmp_path / "LESSONS.md"),
        output_path=str(report_path),
        offline=True,
        apply=False,
        now=now,
    )

    assert result.captcha_excluded == 1
    assert len(result.patterns) == 1
    pat = result.patterns[0]
    serialized_trace = json.dumps(pat.sample_traces)

    # Secrets redacted everywhere
    for raw_secret in secrets:
        assert raw_secret not in result.report_markdown
        assert raw_secret not in serialized_trace

    # Raw coordinates dropped from trace dicts and text
    for forbidden_coord_key in ("resolved_x", "resolved_y", "node_cursor", '"x"', '"y"', '"x1"', '"y1"', '"x2"', '"y2"'):
        assert forbidden_coord_key not in serialized_trace
    for coord_num in ("478", "157", "512", "640"):
        assert coord_num not in serialized_trace
        assert coord_num not in result.report_markdown

    # CAPTCHA flow excluded from patterns and report content
    assert "not a robot" not in result.report_markdown.lower()
    assert "recaptcha" not in result.report_markdown.lower()


# ---------------------------------------------------------------------------
# 3. Mocked Gemini Proposals + Prompt Hygiene + Dry-Run vs --apply Dedup
# ---------------------------------------------------------------------------


def test_mocked_gemini_audit_dry_run_vs_apply_dedup_and_vault_untouched(tmp_path, monkeypatch):
    now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=timezone.utc)
    log_file = tmp_path / "audit.jsonl"
    lessons_file = tmp_path / "assets" / "LESSONS.md"
    lessons_file.parent.mkdir(parents=True, exist_ok=True)
    vault_dir = tmp_path / "assets" / "vault" / "ubuntu_skills"
    vault_dir.mkdir(parents=True, exist_ok=True)

    # Pre-existing rule in LESSONS.md (with older timestamp)
    existing_rule = (
        "- **Trigger**: `search youtube` | **Avoid**: `clicking raw coords` | "
        "**Corrected Action**: `Focus Search input by label before typing` (2026-12-10 09:00)\n"
    )
    lessons_file.write_text("# Lessons\n\n" + existing_rule, encoding="utf-8")

    _write_jsonl(
        log_file,
        [
            {"timestamp": _iso(now - timedelta(hours=5)), "event": "goal_started", "job_id": "j1", "goal": "Search YouTube"},
            {
                "timestamp": _iso(now - timedelta(hours=5)),
                "event": "loop_warning",
                "job_id": "j1",
                "action": "click_mark",
                "args": {"x": 320, "y": 480, "token": "ghp_LeakCheck999999999"},
                "loop_kind": "action_cycle",
            },
            {"timestamp": _iso(now - timedelta(hours=4)), "event": "goal_started", "job_id": "j2", "goal": "Open Settings"},
            {"timestamp": _iso(now - timedelta(hours=4)), "event": "step", "job_id": "j2", "action": "launch_app", "plan_failure_reason": "timeout"},
        ],
    )

    fake_response = json.dumps(
        {
            "lesson_rules": [
                # Duplicate of existing rule (different case/timestamp) -> should be skipped on --apply
                {
                    "trigger": "Search YouTube",
                    "avoid": "clicking raw coords",
                    "corrected_action": "Focus Search input by label before typing",
                },
                # Brand-new rule with raw coords that must be sanitized
                {
                    "trigger": "Open Settings",
                    "avoid": "repeating launch_app at (320, 480)",
                    "corrected_action": "Verify desktop window focus before retrying x=320 y=480",
                },
                # CAPTCHA rule from Gemini -> must be rejected
                {
                    "trigger": "Solve reCAPTCHA",
                    "avoid": "failing bot check",
                    "corrected_action": "Click I'm not a robot",
                },
            ],
            "proposed_playbooks": [
                {
                    "title": "Open Ubuntu Settings Reliably",
                    "goal": "Open Settings",
                    "steps": [
                        "Click Applications menu @ (56, 14)",
                        "Select Settings entry by semantic label",
                    ],
                },
                {
                    "title": "Bypass CAPTCHA",
                    "goal": "Solve captcha",
                    "steps": ["Click I'm not a robot"],
                },
            ],
        }
    )

    fake_client = _FakeGeminiClient(response_text=fake_response)
    cfg = {"cloud_coach": {"enabled": True, "backend": "ai_studio", "model": "gemini-3.8-flash"}}

    with patch("core.cloud_coach.get_secret", return_value="AIzaSyFakeKeyForTest12345"):
        # 1) Dry-run (apply=False) — writes report ONLY, does NOT edit LESSONS.md
        dry_res = wca.run_weekly_audit(
            days=7,
            log_path=str(log_file),
            lessons_path=str(lessons_file),
            output_dir=str(tmp_path / "logs"),
            offline=False,
            apply=False,
            now=now,
            config=cfg,
            client_factory=lambda _k: fake_client,
            project_root=str(tmp_path),
        )

    assert dry_res.mode == "online"
    assert dry_res.applied_rules_count == 0
    assert os.path.isfile(dry_res.report_path)
    assert dry_res.report_path.endswith("weekly_audit_report_2026-12-26.md")
    assert lessons_file.read_text(encoding="utf-8") == "# Lessons\n\n" + existing_rule
    assert list(vault_dir.iterdir()) == []

    # Verify outbound prompt to Gemini has zero raw coords and zero secrets
    assert len(fake_client.calls) == 1
    sent_prompt = fake_client.calls[0]["contents"][0]
    assert "ghp_LeakCheck999999999" not in sent_prompt
    assert "320" not in sent_prompt
    assert "480" not in sent_prompt

    # Verify report contains sanitized playbook & rules, but no raw coords or CAPTCHA
    assert "Open Ubuntu Settings Reliably" in dry_res.report_markdown
    assert "Click Applications menu" in dry_res.report_markdown
    assert "320" not in dry_res.report_markdown
    assert "480" not in dry_res.report_markdown
    assert "56" not in dry_res.report_markdown
    assert "recaptcha" not in dry_res.report_markdown.lower()
    assert "not a robot" not in dry_res.report_markdown.lower()

    # 2) Apply mode (apply=True) — appends ONLY non-duplicate rule, vault still untouched
    with patch("core.cloud_coach.get_secret", return_value="AIzaSyFakeKeyForTest12345"):
        apply_res = wca.run_weekly_audit(
            days=7,
            log_path=str(log_file),
            lessons_path=str(lessons_file),
            output_dir=str(tmp_path / "logs"),
            offline=False,
            apply=True,
            now=now,
            config=cfg,
            client_factory=lambda _k: fake_client,
            project_root=str(tmp_path),
        )

    assert apply_res.applied_rules_count == 1
    assert apply_res.skipped_duplicate_count == 1
    updated_lessons = lessons_file.read_text(encoding="utf-8")
    assert updated_lessons.count("Focus Search input by label before typing") == 1
    assert "**Trigger**: `Open Settings`" in updated_lessons
    assert "320" not in updated_lessons
    assert "480" not in updated_lessons
    assert "not a robot" not in updated_lessons.lower()
    assert list(vault_dir.iterdir()) == []

    # 3) Re-running --apply with same rules skips both as duplicates (idempotent)
    with patch("core.cloud_coach.get_secret", return_value="AIzaSyFakeKeyForTest12345"):
        apply_again = wca.run_weekly_audit(
            days=7,
            log_path=str(log_file),
            lessons_path=str(lessons_file),
            output_dir=str(tmp_path / "logs"),
            offline=False,
            apply=True,
            now=now + timedelta(hours=1),
            config=cfg,
            client_factory=lambda _k: fake_client,
            project_root=str(tmp_path),
        )
    assert apply_again.applied_rules_count == 0
    assert apply_again.skipped_duplicate_count == 2


# ---------------------------------------------------------------------------
# 4. Offline, Disabled, Quota Error, and Missing Log Fallbacks
# ---------------------------------------------------------------------------


def test_offline_and_quota_error_fallbacks_return_exit_zero(tmp_path, monkeypatch):
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    log_file = tmp_path / "audit.jsonl"
    _write_jsonl(
        log_file,
        [
            {"timestamp": _iso(now - timedelta(hours=1)), "event": "goal_started", "job_id": "j1", "goal": "Open app"},
            {"timestamp": _iso(now - timedelta(hours=1)), "event": "needs_help", "job_id": "j1", "summary": "Stuck on login"},
        ],
    )

    # 1. Quota error (429) falls back gracefully to local stats report without leaking key
    secret = "AIzaSyQuotaSecret999"
    quota_client = _FakeGeminiClient(exc=RuntimeError(f"429 RESOURCE_EXHAUSTED for {secret}"))
    cfg_on = {"cloud_coach": {"enabled": True, "backend": "ai_studio"}}
    with patch("core.cloud_coach.get_secret", return_value=secret):
        quota_res = wca.run_weekly_audit(
            days=7,
            log_path=str(log_file),
            lessons_path=str(tmp_path / "LESSONS.md"),
            output_path=str(tmp_path / "quota_report.md"),
            offline=False,
            apply=False,
            now=now,
            config=cfg_on,
            client_factory=lambda _k: quota_client,
            project_root=str(tmp_path),
        )
    assert quota_res.mode == "local_fallback"
    assert quota_res.fallback_reason == "quota_exceeded"
    assert secret not in quota_res.report_markdown
    assert os.path.isfile(quota_res.report_path)

    # 2. Missing log file still exits 0 and writes a valid empty report via CLI main()
    missing_report = tmp_path / "missing_report.md"
    rc_missing = wca.main(
        [
            "--days",
            "7",
            "--log-path",
            str(tmp_path / "does_not_exist.jsonl"),
            "--lessons-path",
            str(tmp_path / "LESSONS.md"),
            "--output",
            str(missing_report),
            "--offline",
        ]
    )
    assert rc_missing == 0
    assert missing_report.is_file()
    assert "missing" in missing_report.read_text(encoding="utf-8").lower()

    # 3. Offline CLI flag exits 0 and writes local stats report
    offline_report = tmp_path / "offline_report.md"
    rc_offline = wca.main(
        [
            "--days",
            "7",
            "--log-path",
            str(log_file),
            "--lessons-path",
            str(tmp_path / "LESSONS.md"),
            "--output",
            str(offline_report),
            "--offline",
        ]
    )
    assert rc_offline == 0
    content = offline_report.read_text(encoding="utf-8")
    assert "offline" in content.lower()
    assert "Open app" in content

    # 4. Disabled CloudCoach never calls client_factory and falls back locally
    called = []
    disabled_res = wca.run_weekly_audit(
        days=7,
        log_path=str(log_file),
        lessons_path=str(tmp_path / "LESSONS.md"),
        output_path=str(tmp_path / "disabled_report.md"),
        offline=False,
        apply=False,
        now=now,
        config={"cloud_coach": {"enabled": False}},
        client_factory=lambda _k: called.append(_k),
        project_root=str(tmp_path),
    )
    assert called == []
    assert disabled_res.mode == "local_fallback"
    assert disabled_res.fallback_reason == "cloud_coach_disabled"

    # 5. Missing Gemini API key falls back locally without calling client_factory
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("core.cloud_coach.get_secret", return_value=None):
        no_key_res = wca.run_weekly_audit(
            days=7,
            log_path=str(log_file),
            lessons_path=str(tmp_path / "LESSONS.md"),
            output_path=str(tmp_path / "nokey_report.md"),
            offline=False,
            apply=False,
            now=now,
            config={"cloud_coach": {"enabled": True, "backend": "ai_studio"}},
            client_factory=lambda _k: called.append(_k),
            project_root=str(tmp_path),
        )
    assert called == []
    assert no_key_res.mode == "local_fallback"
    assert no_key_res.fallback_reason == "missing_api_key"

