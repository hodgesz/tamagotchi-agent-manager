"""Commands that are also phrases of the speech-to-text prompt must get through; a long echo of the prompt must not."""
from stt import PROMPT, clean_transcript


def test_short_commands_from_the_prompt_survive():
    for said in ("What did I miss?", "I want a burrito.", "New task: fix the backend", "Devin, fix the search API",
                 "Claude Code, report on the crawler backend", "Focus on.", "Yes."):
        assert clean_transcript(said) == said


def test_the_prompt_echoed_back_is_dropped():
    assert clean_transcript(PROMPT) == ""
    assert clean_transcript("Claude Code, Codex, Devin. Yes. No. Repeat. Focus on. Focus off.") == ""


def test_another_script_is_dropped_in_english():
    assert clean_transcript("Привет как дела") == ""
