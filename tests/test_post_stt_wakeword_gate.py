import pytest
from core.wakeword_booster import WakeWordBooster
from core.llm import LocalLLM


def test_post_stt_wake_word_verification_always_required_outside_followup():
    """
    Post-STT wake-word / explicit-address verification must apply ALWAYS to transcribed audio
    (both in normal desktop mode and in gaming mode) unless in an active follow-up conversation
    or submitted as typed text input.
    """
    # 1. Non-gaming mode (is_game_active=False), outside follow-up (in_followup_mode=False):
    # Ambient audio / unaddressed speech without 'Libra' MUST be rejected!
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "open roblox", is_game_active=False, in_followup_mode=False
    )
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "close chrome", is_game_active=False, in_followup_mode=False
    )
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "what is the weather today", is_game_active=False, in_followup_mode=False
    )
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "I was thinking about playing some roblox later", is_game_active=False, in_followup_mode=False
    )

    # 2. Gaming mode (is_game_active=True), outside follow-up (in_followup_mode=False):
    # Ambient chatter without 'Libra' MUST also be rejected!
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "open roblox", is_game_active=True, in_followup_mode=False
    )
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "push B site", is_game_active=True, in_followup_mode=False
    )

    # 3. Gaming mode EVEN IF in_followup_mode=True: gaming mode strictly forbids follow-up bypass
    assert not WakeWordBooster.verify_post_stt_wake_address(
        "open roblox", is_game_active=True, in_followup_mode=True
    )

    # 4. Explicit wake-word address ('Hey Libra ...', 'Libra ...') is allowed in both modes
    assert WakeWordBooster.verify_post_stt_wake_address(
        "Hey Libra open roblox", is_game_active=False, in_followup_mode=False
    )
    assert WakeWordBooster.verify_post_stt_wake_address(
        "Libra close discord", is_game_active=False, in_followup_mode=False
    )
    assert WakeWordBooster.verify_post_stt_wake_address(
        "Hey Libra what time is it", is_game_active=True, in_followup_mode=False
    )

    # 5. Active follow-up window in desktop mode (is_game_active=False, in_followup_mode=True) allows follow-up turns
    assert WakeWordBooster.verify_post_stt_wake_address(
        "what about tomorrow?", is_game_active=False, in_followup_mode=True
    )

    # 6. Typed text input (from_text_input=True) is explicitly submitted by user and allowed
    assert WakeWordBooster.verify_post_stt_wake_address(
        "open notepad", is_game_active=False, in_followup_mode=False, from_text_input=True
    )


def test_unaddressed_transcript_cannot_trigger_actions_outside_followup():
    """
    Confirm that a transcript with no 'Libra'/wake word anywhere in it is blocked by the
    voice worker post-STT gate before reaching open_app, close_app, or any other action-taking command
    outside of an active follow-up conversation.
    """
    unaddressed_action_transcripts = [
        "it would be fun to open roblox sometime",
        "open roblox",
        "launch spotify",
        "close chrome",
        "close discord",
        "shut down my computer",
        "mute volume",
        "take a screenshot",
    ]
    for transcript in unaddressed_action_transcripts:
        assert not WakeWordBooster.verify_post_stt_wake_address(
            transcript, is_game_active=False, in_followup_mode=False, from_text_input=False
        ), f"Unaddressed transcript '{transcript}' must be blocked outside follow-up mode"
        assert not WakeWordBooster.verify_post_stt_wake_address(
            transcript, is_game_active=True, in_followup_mode=False, from_text_input=False
        ), f"Unaddressed transcript '{transcript}' must be blocked in gaming mode"
