import pytest
from core.command_normalizer import (
    WAKE_PREFIXES,
    POLITE_PREFIXES,
    POLITE_SUFFIXES,
    OPEN_VERBS,
    MAX_TARGET_WORDS,
    strip_command_prefixes,
    match_open_app_command,
    resolve_app_target,
)


def test_constants_defined():
    assert "hey libra" in WAKE_PREFIXES
    assert "please" in POLITE_PREFIXES
    assert "thank you" in POLITE_SUFFIXES
    assert OPEN_VERBS == ("open", "launch", "start", "run", "play")
    assert MAX_TARGET_WORDS == 4


@pytest.mark.parametrize(
    "text,expected",
    [
        ("hey libra open chrome", "open chrome"),
        ("ok libra launch spotify", "launch spotify"),
        ("okay libra start discord", "start discord"),
        ("libra, could you open the calculator please", "open the calculator"),
        ("Please play Valorant.", "play valorant"),
        ("can you open notepad", "open notepad"),
        ("would you run steam for me", "run steam"),
        ("i want you to launch chrome thanks", "launch chrome"),
        ("go ahead and start game thank you", "start game"),
        ("just open calc", "open calc"),
        ("libra", ""),
        ("please", ""),
        ("  , ! ? ", ""),
        ("", ""),
    ],
)
def test_strip_command_prefixes(text, expected):
    res = strip_command_prefixes(text)
    assert res == expected
    # Idempotence requirement:
    assert strip_command_prefixes(res) == res


@pytest.mark.parametrize(
    "text,expected_target",
    [
        ("hey libra open chrome", "chrome"),
        ("Please play Valorant.", "valorant"),
        ("libra, could you open the calculator please", "calculator"),
        ("launch my spotify", "spotify"),
        ("can you tell me how to open a pdf", None),
        ("I was going to play valorant but my ping is bad", None),
        ("what does open source mean", None),
        ("open chrome and search for cats", None),
        ("play", None),
        ("open", None),
        ("play me some music from the 90s while I work on my homework", None),
        ("", None),
        ("   ", None),
        ("! , ?", None),
    ],
)
def test_match_open_app_command_spec_cases(text, expected_target):
    assert match_open_app_command(text) == expected_target


@pytest.mark.parametrize(
    "text,expected",
    [
        # Target empty (positive & negative)
        ("open", None),
        ("open spotify", "spotify"),
        ("open my", None),
        ("open the", None),
        # Target word limit (> 4 words vs <= 4 words)
        ("open one two three four five", None),
        ("open one two three four", "one two three four"),
        # Compound signal rejection
        ("open discord and chat", None),
        ("launch steam then game", None),
        ("open browser but not edge", None),
        ("open notepad because i need notes", None),
        ("open calc so i can add", None),
        ("open file that is on desktop", None),
        ("open spotify when ready", None),
        ("open music while studying", None),
        ("open edge if chrome fails", None),
        ("open spotify?", None),
        # Pronoun / filler rejection
        ("open it", None),
        ("launch this", None),
        ("start that", None),
        ("run something", None),
        ("play anything", None),
        ("open this app", None),
    ],
)
def test_match_open_app_command_rejection_rules(text, expected):
    assert match_open_app_command(text) == expected


def test_resolve_app_target():
    known = {
        "chrome": {"path": "C:/chrome.exe", "aliases": ["google chrome", "gchrome"]},
        "valorant": ["valo"],
        "chess": {"path": "C:/chess.exe"},
        "vscode": {"path": "C:/code.exe"},
        "dropbox": {"path": "C:/dropbox.exe"},
    }

    # Exact matches
    assert resolve_app_target("chrome", known) == "chrome"
    assert resolve_app_target("CHROME", known) == "chrome"
    assert resolve_app_target("chrome.exe", known) == "chrome"
    assert resolve_app_target("google chrome", known) == "chrome"
    assert resolve_app_target("gchrome", known) == "chrome"
    assert resolve_app_target("valo", known) == "valorant"
    assert resolve_app_target("valorant", known) == "valorant"

    # Unique prefix matches
    assert resolve_app_target("chro", known) == "chrome"
    assert resolve_app_target("vsc", known) == "vscode"

    # Ambiguous prefix matches
    assert resolve_app_target("ch", known) is None  # matches chrome and chess

    # Never match mid-name substrings
    assert resolve_app_target("rome", known) is None
    assert resolve_app_target("code", known) is None
    assert resolve_app_target("box", known) is None

    # Edge cases
    assert resolve_app_target("", known) is None
    assert resolve_app_target("chrome", {}) is None
