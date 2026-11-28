import pytest
from unittest.mock import MagicMock, patch

from core.llm import LocalLLM, _should_fast_path_open_app
from core.command_normalizer import match_open_app_command
from core.wakeword_booster import WakeWordBooster


@pytest.fixture(scope="module")
def reviewer_llm():
    """Creates a real LocalLLM instance for deterministic prompt/routing review."""
    return LocalLLM()


class TestRobloxPopUpAndCloseSafety:
    """Verify closing Chrome or other apps never triggers Roblox or unintended launches."""

    @pytest.mark.parametrize(
        "prompt,expected_action,expected_target",
        [
            ("close chrome", "close_app", "chrome"),
            ("please close my chrome for me", "close_app", "chrome"),
            ("can you close google chrome right now", "close_app", "google chrome"),
            ("shut down discord", "close_app", "discord"),
            ("close notepad", "close_app", "notepad"),
        ],
    )
    def test_closing_apps_targets_exact_app_never_roblox(self, reviewer_llm, prompt, expected_action, expected_target):
        res = reviewer_llm.plan(prompt, dry_run=True, client_scope="local_desktop")
        assert res["action"] == expected_action
        assert res.get("target") == expected_target
        assert "roblox" not in str(res).lower()

    @pytest.mark.parametrize(
        "statement",
        [
            "when I close my chrome, roblox randomly pops up",
            "why did roblox open when I closed chrome?",
            "every time I exit chrome or other stuff, roblox opens",
            "it would be fun to open roblox sometime",
            "don't open roblox, just tell me why it popped up",
        ],
    )
    def test_conversational_mentions_of_closing_chrome_or_roblox_never_act(self, reviewer_llm, statement):
        with patch.object(reviewer_llm, "call_ollama", return_value='{"action": "chat", "query": ""}'):
            res = reviewer_llm.plan(statement, dry_run=True, client_scope="local_desktop")
        assert res["action"] not in ("open_app", "close_app"), (
            f"Conversational query '{statement}' misrouted to {res['action']}"
        )
        assert not WakeWordBooster.verify_post_stt_wake_address(
            statement, is_game_active=False, in_followup_mode=False, from_text_input=False
        )


class TestAgeRange5To60ReviewerMatrix:
    """
    Reviewer test matrix covering users from age 5 to 60:
    ensures kids' playful/imaginative phrasing, teen gaming slang,
    adult productivity/coding, and senior polite/hesitant queries
    all route accurately and safely.
    """

    @pytest.mark.parametrize(
        "age_group,prompt,forbidden_actions",
        [
            # Age 5-10: Young children
            ("age_5_10", "why is the sky blue?", {"open_app", "close_app"}),
            ("age_5_10", "tell me a story about a friendly dinosaur", {"open_app", "close_app"}),
            ("age_5_10", "play a dinosaur game with me", {"open_app", "close_app"}),
            ("age_5_10", "open a present for me", {"open_app", "close_app"}),
            ("age_5_10", "what is 7 plus 8?", {"open_app", "close_app"}),
            ("age_5_10", "i want to play roblox later", {"open_app", "close_app"}),
            # Age 13-22: Teens / Gamers / Students
            ("age_13_22", "bro my ping in valorant is terrible tonight", {"open_app", "close_app"}),
            ("age_13_22", "how do i solve quadratic equations?", {"open_app", "close_app"}),
            ("age_13_22", "don't open roblox, just explain how lua works", {"open_app", "close_app"}),
            ("age_13_22", "what does open source mean?", {"open_app", "close_app"}),
            # Age 25-45: Working adults / Developers
            ("age_25_45", "how do I exit vim without saving?", {"open_app", "close_app"}),
            ("age_25_45", "explain how docker containers work", {"open_app", "close_app"}),
            ("age_25_45", "can you tell me how to open chrome extensions?", {"open_app", "close_app"}),
            ("age_25_45", "start a conversation about system architecture", {"open_app", "close_app"}),
            # Age 50-60+: Older adults / Polite / Hesitant
            ("age_50_60", "excuse me, could you please tell me how to check my email?", {"open_app", "close_app"}),
            ("age_50_60", "why did my browser close by itself?", {"open_app", "close_app"}),
            ("age_50_60", "how do I close a window on Windows 11?", {"open_app", "close_app"}),
            ("age_50_60", "thank you, have a lovely evening", {"open_app", "close_app"}),
        ],
    )
    def test_diverse_age_queries_never_misroute_to_app_control(self, reviewer_llm, age_group, prompt, forbidden_actions):
        with patch.object(reviewer_llm, "call_ollama", return_value='{"action": "chat", "query": ""}'):
            res = reviewer_llm.plan(prompt, dry_run=True, client_scope="local_desktop")
        assert res["action"] not in forbidden_actions, (
            f"[{age_group}] Prompt '{prompt}' unexpectedly triggered '{res['action']}' ({res})"
        )

    @pytest.mark.parametrize(
        "prompt,expected_action,expected_target_substr",
        [
            ("hey libra, open notepad", "open_app", "notepad"),
            ("could you please open chrome for me", "open_app", "chrome"),
            ("please close chrome for me, thank you", "close_app", "chrome"),
            ("close notepad", "close_app", "notepad"),
        ],
    )
    def test_explicit_app_commands_still_work(self, reviewer_llm, prompt, expected_action, expected_target_substr):
        res = reviewer_llm.plan(prompt, dry_run=True, client_scope="local_desktop")
        assert res["action"] == expected_action
        args = res.get("args") or {}
        target = (
            res.get("target")
            or res.get("target_app")
            or res.get("app_id")
            or args.get("app_name")
            or args.get("app_id")
            or ""
        ).lower()
        assert expected_target_substr in target

    def test_remote_sandbox_blocks_app_control(self, reviewer_llm):
        res_open = reviewer_llm.plan("open chrome", dry_run=True, client_scope="remote_web")
        assert res_open["action"] == "sandboxed_blocked"
        res_close = reviewer_llm.plan("close chrome", dry_run=True, client_scope="remote_web")
        assert res_close["action"] == "sandboxed_blocked"
