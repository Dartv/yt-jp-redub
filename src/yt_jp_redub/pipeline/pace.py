"""How long spoken Japanese takes: shared by translation (length budgets) and dubbing (time-fit)."""

from __future__ import annotations

BASE_SEC = 0.85  # fixed cost of any TTS utterance (measured on IndexTTS-2.5: ~0.9 s)
SEC_PER_CHAR = 0.11  # natural pace per kana/kanji (measured: 0.112 s)
PAUSE_SEC = 0.5  # how far into the pause after a line its Japanese may run (the subtitle stays up as long)
_SILENT = set("、。！？!?…「」『』（）()・ー～〜,.")


def spoken_len(text: str) -> int:
    """Characters that take time to say (punctuation and long-vowel marks excluded)."""
    return sum(1 for ch in text if not ch.isspace() and ch not in _SILENT) or 1


def max_speech_sec(text: str) -> float:
    """The longest a TTS take of `text` may plausibly need: anything longer is the model running
    on (on 1-3 kana interjections IndexTTS tends to babble on, or drift into English)."""
    drawn_out = sum(text.count(ch) for ch in "ー～〜")  # not counted in spoken_len, but they take time
    return 0.6 + 0.2 * (spoken_len(text) + drawn_out)


def char_range(seconds: float, speedup: float = 1.15) -> tuple[int, int]:
    """How many characters fill `seconds` at a natural pace: at most what fits with a little
    speed-up, at least enough that the voice doesn't drag or stop early. Even a short retort gets
    room for a complete form (してない)."""
    most = max(5, int((seconds * speedup - BASE_SEC) / SEC_PER_CHAR))
    return max(2, round(most * 0.6)), most
