"""Text rewritten the way a person would read it aloud, just before it is spoken.

Speech models read "10:30" as "ten colon thirty" or "one thousand thirty", and a phone
number as one huge number. The transcript keeps the written form; only the audio uses
this one.
"""

import re

from app.conversation.locales import normalize_language

_ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty"}

_TIME = re.compile(
    r"\b(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?:\s*(?P<half>[ap])\.?\s?m\.?)?(?![\w:])",
    re.IGNORECASE,
)
# A run of at least six digits, possibly grouped with spaces or dashes: a phone number,
# a code or a reference. Read digit by digit, a short pause between groups.
_DIGITS = re.compile(r"\+?\d[\d -]{4,}\d")
_TITLES = re.compile(r"\b(Dr|Mr|Mrs|Ms)\.\s")
_TITLE_WORDS = {"Dr": "Doctor", "Mr": "Mister", "Mrs": "Missus", "Ms": "Miz"}


def _number(value: int) -> str:
    if value < 20:
        return _ONES[value]
    tens, ones = divmod(value, 10)
    return _TENS[tens] + ("" if ones == 0 else " " + _ONES[ones])


def _time(match: re.Match[str]) -> str:
    hour, minute = int(match["hour"]), int(match["minute"])
    half = (match["half"] or "").lower()
    if half and hour > 12:
        return match.group()
    if not half and hour > 12:
        # A 24-hour time is said on the 12-hour clock: "14:30" is "two thirty p.m.".
        hour, half = hour - 12, "p"
    spoken_hour = _number(hour) if hour else "twelve"
    if minute == 0:
        words = spoken_hour + ("" if half else " o'clock")
    elif minute < 10:
        words = f"{spoken_hour} oh {_ONES[minute]}"
    else:
        words = f"{spoken_hour} {_number(minute)}"
    return words + (f" {half}.m." if half else "")


def _digits(match: re.Match[str]) -> str:
    text = match.group()
    if sum(c.isdigit() for c in text) < 6 or re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    groups = [group for group in re.split(r"[ -]+", text) if group]
    spoken = [
        ("plus " if group.startswith("+") else "") + " ".join(c for c in group if c.isdigit())
        for group in groups
    ]
    return ", ".join(spoken)


# An appointment number, said letter by letter and digit by digit: "A, 1 0 4 2".
_REFERENCE = re.compile(r"\bA-(\d{1,7})\b")

# A name with "ji" (or bhai, ben, sahab) in another script: "Nimit जी" or "Nimitજી" when
# the name is stored in English letters. The voice changes language between the two
# and pauses there (18 Nov), so the honorific is said in the name's script: "Nimit ji",
# "निमित जी", "નિમિત જી".
_HONORIFICS: dict[str, tuple[str, str, str]] = {
    # Latin, Devanagari, Gujarati
    "ji": ("ji", "जी", "જી"),
    "bhai": ("bhai", "भाई", "ભાઈ"),
    "ben": ("ben", "बेन", "બેન"),
    "sahab": ("sahab", "साहब", "સાહેબ"),
}
_BY_WRITING = {written.casefold(): forms for forms in _HONORIFICS.values() for written in forms}
_DEVANAGARI = "ऀ-ॿ"
_GUJARATI = "઀-૿"
_HONORIFIC = re.compile(
    r"(?P<name>(?:[A-Za-z]{2,}|[ऀ-ॿ]{2,}|[઀-૿]{2,}))"
    r"(?P<gap>\s?)"
    r"(?P<title>" + "|".join(sorted(_BY_WRITING, key=len, reverse=True)) + r")"
    r"(?![A-Za-z" + _DEVANAGARI + _GUJARATI + r"])",
    re.IGNORECASE,
)


def _script(word: str) -> int:
    first = word[0]
    if "ऀ" <= first <= "ॿ":
        return 1
    if "઀" <= first <= "૿":
        return 2
    return 0


def _one_script(match: re.Match[str]) -> str:
    name, title = match["name"], match["title"]
    script = _script(name)
    if script == _script(title):
        # Already one script ("निमित जी", "Nimit ji", "નિમિતભાઈ"): as written.
        return match[0]
    return f"{name} {_BY_WRITING[title.casefold()][script]}"


def one_script_honorifics(text: str) -> str:
    """ "Nimit जी" as "Nimit ji", "निमित ji" as "निमित जी": a name and its honorific in
    one script, so they are said together, in every language."""
    return _HONORIFIC.sub(_one_script, text)


def speakable(text: str, language: str | None = None) -> str:
    code = normalize_language(language or "en")
    text = one_script_honorifics(text)
    text = _REFERENCE.sub(lambda match: "A, " + " ".join(match[1]), text)
    text = _DIGITS.sub(_digits, text)
    if code in {"en", "hi-Latn"}:
        text = _TIME.sub(_time, text).replace(".m..", ".m.")
        text = _TITLES.sub(lambda match: _TITLE_WORDS[match[1]] + " ", text)
        text = text.replace(" & ", " and ")
    return text
