import pytest
from tools.window_context import (
    ActiveWindowEngine,
    NON_GAME_EXECUTABLES,
    _is_known_non_game_exe,
    classify_app_category,
)


def test_non_game_executables_set():
    expected = {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "code.exe",
        "notepad.exe",
    }
    assert NON_GAME_EXECUTABLES == expected


def test_chrome_window_titled_best_roblox_game_ever_youtube_not_classified_as_game():
    """Test: a chrome.exe window titled 'Best Roblox Game Ever - YouTube' is NOT classified as a game."""
    assert classify_app_category("chrome.exe", "Best Roblox Game Ever - YouTube") == "browser"

    engine = ActiveWindowEngine()
    engine.set_mock_window({
        "hwnd": 1001,
        "pid": 4321,
        "process_name": "chrome.exe",
        "window_title": "Best Roblox Game Ever - YouTube",
        "app_category": "general",
    })
    info = engine.get_active_window_info(dry_run=True)
    assert info["app_category"] == "browser"
    assert info["app_category"] != "game"
    assert engine.detect_running_game(dry_run=True) is None

    # Even if process_name lookup transiently returned empty/Unknown while title lacks ' - Google Chrome',
    # when process_name is chrome.exe (or full path), it must never be classified as 'game'.
    engine.set_mock_window({
        "hwnd": 1002,
        "pid": 4321,
        "process_name": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "window_title": "Best Roblox Game Ever - YouTube",
    })
    info2 = engine.get_active_window_info(dry_run=True)
    assert info2["app_category"] == "browser"
    assert engine.detect_running_game(dry_run=True) is None


@pytest.mark.parametrize(
    "exe,expected",
    [
        ("chrome.exe", True),
        ("CHROME.EXE", True),
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe", True),
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", True),
        ("firefox.exe", True),
        ("brave.exe", True),
        ("opera.exe", True),
        ("code.exe", True),
        (r"C:\Users\User\AppData\Local\Programs\Microsoft VS Code\Code.exe", True),
        ("notepad.exe", True),
        (r"C:\Windows\System32\notepad.exe", True),
        ("robloxplayerbeta.exe", False),
        ("valorant.exe", False),
        ("", False),
        ("   ", False),
        (None, False),
    ],
)
def test_is_known_non_game_exe(exe, expected):
    assert _is_known_non_game_exe(exe) is expected


@pytest.mark.parametrize(
    "exe,title,expected_category",
    [
        ("chrome.exe", "Best Roblox Game Ever - YouTube", "browser"),
        ("chrome.exe", "Roblox - Play Free Games", "browser"),
        ("msedge.exe", "Play Minecraft Free Online - Microsoft Edge", "browser"),
        ("firefox.exe", "Overwatch 2 News & Updates - Mozilla Firefox", "browser"),
        ("brave.exe", "Valorant Champions Tour Live Stream - Brave", "browser"),
        ("opera.exe", "Cyberpunk 2077 Walkthrough and Guides", "browser"),
        ("code.exe", "game_engine.py - Visual Studio Code", "ide"),
        ("Code.exe", "game_engine.py - Visual Studio Code", "ide"),
        (r"C:\Program Files\Microsoft VS Code\Code.exe", "roblox_script.lua - Visual Studio Code", "ide"),
        ("notepad.exe", "my game notes.txt - Notepad", "document"),
        (r"C:\Windows\notepad.exe", "roblox_logins.txt - Notepad", "document"),
        (r"C:\Program Files\Google\Chrome\Application\Chrome.EXE", "Roblox - Play Free Games", "browser"),
    ],
)
def test_non_game_apps_with_game_titles_not_classified_as_game(exe, title, expected_category):
    category = classify_app_category(exe, title)
    assert category != "game"
    assert category == expected_category

    engine = ActiveWindowEngine()
    engine.set_mock_window({
        "hwnd": 2001,
        "pid": 5000,
        "process_name": exe,
        "window_title": title,
    })
    info = engine.get_active_window_info(dry_run=True)
    assert info["app_category"] == expected_category
    assert info["app_category"] != "game"


@pytest.mark.parametrize(
    "exe,title",
    [
        ("RobloxPlayerBeta.exe", "Roblox"),
        ("VALORANT-Win64-Shipping.exe", "VALORANT"),
        ("valorant.exe", "VALORANT"),
        ("overwatch.exe", "Overwatch"),
        ("cs2.exe", "Counter-Strike 2"),
        ("League of Legends.exe", "League of Legends"),
        ("custom-shipping.exe", "My Unreal Project"),
        ("somegame.exe", "Some Random Window"),
        (None, "Roblox"),
        (None, "VALORANT"),
    ],
)
def test_genuine_games_classified_as_game(exe, title):
    assert classify_app_category(exe, title) == "game"


@pytest.mark.parametrize(
    "exe,title,expected",
    [
        (None, None, "general"),
        ("", "", "general"),
        ("   ", "", "general"),
        (None, "Random Document Title", "general"),
        ("notepad.exe", "", "document"),
        ("cmd.exe", "Command Prompt", "terminal"),
        ("powershell.exe", "Windows PowerShell", "terminal"),
    ],
)
def test_empty_and_edge_cases(exe, title, expected):
    assert classify_app_category(exe, title) == expected
