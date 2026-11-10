import pytest
from core.llm import _should_fast_path_open_app as llm_should_fast_path
from ui.gui import _should_fast_path_open_app as gui_should_fast_path


@pytest.mark.parametrize("helper", [llm_should_fast_path, gui_should_fast_path])
def test_open_chrome_fast_path(helper):
    known = {"chrome": "/path/to/chrome.exe"}
    res = helper("open chrome", known)
    assert res == "chrome"


@pytest.mark.parametrize("helper", [llm_should_fast_path, gui_should_fast_path])
def test_tell_me_how_to_open_chrome_extensions_rejected(helper):
    known = {"chrome": "/path/to/chrome.exe"}
    res = helper("tell me how to open chrome extensions", known)
    assert res is None


@pytest.mark.parametrize("helper", [llm_should_fast_path, gui_should_fast_path])
def test_i_want_to_play_valorant_tonight_rejected(helper):
    known = {"valorant": "/path/to/valorant.exe"}
    res = helper("I want to play valorant tonight with friends", known)
    assert res is None


@pytest.mark.parametrize("helper", [llm_should_fast_path, gui_should_fast_path])
def test_play_valorant_when_in_known_apps_and_not(helper):
    known_with = {"valorant": "/path/to/valorant.exe"}
    known_without = {"chrome": "/path/to/chrome.exe"}

    assert helper("play valorant", known_with) == "valorant"
    assert helper("play valorant", known_without) is None


@pytest.mark.parametrize("helper", [llm_should_fast_path, gui_should_fast_path])
def test_polite_prefixes_and_suffixes_handled(helper):
    known = {"spotify": "spotify", "calculator": "calc"}
    assert helper("hey libra, please launch spotify thanks", known) == "spotify"
    assert helper("could you start the calculator for me", known) == "calculator"
