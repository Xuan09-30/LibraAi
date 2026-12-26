import pytest
from core.llm import LocalLLM


def test_conversational_play_some_roblox_later_does_not_trigger_open_app():
    """
    Test: 'I was thinking about how fun it would be to play some roblox later'
    does NOT trigger open_app.
    """
    llm = LocalLLM()
    llm.call_ollama = lambda *a, **kw: '{"action": "chat", "query": ""}'

    query = "I was thinking about how fun it would be to play some roblox later"
    res = llm.plan(query, dry_run=True)
    assert res.get("action") != "open_app", (
        f"Expected conversational utterance not to trigger open_app, but got: {res}"
    )
    assert res.get("action") == "chat"


@pytest.mark.parametrize(
    "query",
    [
        "I was thinking about how fun it would be to play some roblox later",
        "Hey Libra I was thinking about how fun it would be to play some roblox later",
        "do you think I should open chrome or edge for web development",
        "I used to play valorant back in college",
        "sometimes when I open discord my mic stops working",
    ],
)
def test_mid_sentence_open_verbs_do_not_trigger_open_app(query):
    llm = LocalLLM()
    llm.call_ollama = lambda *a, **kw: '{"action": "chat", "query": ""}'
    res = llm.plan(query, dry_run=True)
    assert res.get("action") != "open_app", f"Query '{query}' should not trigger open_app, got {res}"


@pytest.mark.parametrize(
    "query,expected_app",
    [
        ("open roblox", "roblox"),
        ("Hey Libra, open roblox", "roblox"),
        ("Hey Libra, please launch discord", "discord"),
        ("Can you open notepad for me", "notepad"),
        ("boot up valorant", "valorant"),
    ],
)
def test_anchored_open_app_commands_still_work(query, expected_app):
    llm = LocalLLM()
    res = llm.plan(query, dry_run=True)
    assert res.get("action") == "open_app"
    assert expected_app in str(res.get("app_id", "")).lower() or expected_app in str(res.get("args", {})).lower()
