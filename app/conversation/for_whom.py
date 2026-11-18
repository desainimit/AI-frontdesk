"""Whether the caller spoke of booking for someone else ("for my mother", "मेरी माँ के
लिए", "મારી દીકરી માટે"), in the call's language or in English, which callers mix in.

The model decides who an appointment is for. This only catches a booking proposed in
the caller's own name after they spoke of someone else, and a "name" that is only a
relation ("my mother"), so neither is booked as it stands.
"""

import re
import unicodedata
from functools import cache

from app.languages import pack

# Indic vowel signs are not word characters to `\w`; they belong to the word.
_LEFT, _RIGHT = r"(?<![\wऀ-૿])", r"(?![\wऀ-૿])"
# Words left over from "for my mother": not a name.
_LEFTOVER = frozenset(
    {
        "for",
        "the",
        "ke",
        "ki",
        "liye",
        "के",
        "की",
        "लिए",
        "માટે",
        "für",
        "para",
        "pour",
        "de",
        "la",
        "le",
    }
)


@cache
def _pattern(language: str) -> re.Pattern[str] | None:
    parts = [
        part
        for part in dict.fromkeys((pack(language).someone_else, pack("en").someone_else))
        if part
    ]
    if not parts:
        return None
    return re.compile(
        _LEFT + "(?:" + "|".join(f"(?:{part})" for part in parts) + ")" + _RIGHT,
        re.IGNORECASE,
    )


def _plain(text: str) -> str:
    # A typographic apostrophe (U+2019, as in French) as a plain one.
    return unicodedata.normalize("NFC", text.replace(chr(0x2019), "'"))


# The caller themselves, as a name in a list of people to book ("me and my wife").
_THEMSELVES = frozenset(
    {
        "me",
        "myself",
        "self",
        "मैं",
        "मुझे",
        "मेरा",
        "खुद",
        "ख़ुद",
        "main",
        "mujhe",
        "mera",
        "khud",
        "હું",
        "મારું",
        "પોતે",
        "ich",
        "mich",
        "yo",
        "mí",
        "moi",
        "eu",
        "mim",
    }
)


def themselves(name: str) -> bool:
    """Whether the name means the caller themselves ("me", "मैं", "હું")."""
    return _plain(name).strip(" .,!?").casefold() in _THEMSELVES


def for_someone_else(text: str, language: str) -> bool:
    pattern = _pattern(language)
    return bool(pattern and pattern.search(_plain(text)))


def only_a_relation(name: str, language: str) -> bool:
    """Whether the name is only who they are to the caller ("my mother", "मेरी माँ")."""
    pattern = _pattern(language)
    if pattern is None or not pattern.search(_plain(name)):
        return False
    rest = re.findall(r"[\wऀ-૿]+", pattern.sub(" ", _plain(name)))
    return all(word.casefold() in _LEFTOVER for word in rest)
