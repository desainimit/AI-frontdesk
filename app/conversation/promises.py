"""A reply that says "let me check" has promised the caller a lookup.

A model sometimes says it ("मैं अभी देख लेती हूँ") and stops without looking anything
up, so the caller hears "let me check" and then silence. The server notices the
promise and has the model keep it.
"""

import re
from typing import Any

_PROMISE = re.compile(
    "|".join(
        (
            # English
            r"\b(let me|i'll|i will|i'm going to|let's)\s+(just\s+|quickly\s+)?"
            r"(check|see|look|pull up|find|have a look|take a look)\b",
            # Hindi
            r"देख\s?(ती|ता|ते|ूँ|ूं|\s?ले)",
            r"चेक\s?कर",
            r"पता\s?कर",
            # Hinglish
            r"\bdekh\s?(ti|ta|te|leti|leta|lete|lu|loon)\b",
            r"\bcheck\s?kar",
            r"\bpata\s?kar",
            # Gujarati ("જોઈએ" alone also means "need", so it is left out)
            r"જોઈ\s?(લઉં|લઈએ|લઉ)",
            r"જોઉં",
            r"તપાસ",
            r"ચેક\s?કર",
            # Spanish, French, German, Portuguese
            r"\b(d[ée]jeme ver|voy a (mirar|ver|revisar))\b",
            r"\bje (regarde|v[ée]rifie)\b",
            r"\bich (schaue|sehe|pr[üu]fe)\b",
            r"\b(vou (ver|olhar|verificar)|deixa eu ver)\b",
        )
    ),
    re.IGNORECASE,
)


# "Booked", "I'm booking it now": only the server books, after the caller's yes.
_BOOKED = re.compile(
    "|".join(
        (
            r"\b(is|it's|you're|you are|have|i've|i have|i'll|i will|all)\s+"
            r"(now\s+|just\s+)?(booked|book it|set|confirmed)\b",
            r"(?<!not )(?<!fully )(?<!n't )(?<!never )\bbooked\b",
            r"\b(?:i've|we've|i have|we have|i|we) (?:just |now |already )?"
            r"(?:scheduled|rescheduled|confirmed|reserved|moved|cancelled|canceled)\b",
            r"\b(?:appointment|visit|booking) (?:has been|is now|was) "
            r"(?:scheduled|rescheduled|confirmed|moved|cancelled|canceled)\b",
            r"\b(?:he reservado|j'ai réservé|ich habe .{1,60} gebucht|agendei)\b",
            # Hindi and Hinglish
            r"बुक\s?(कर\s?(दिया|दी|दिए|देती|देता|रही|रहा)|हो\s?(गया|गई|चुका))",
            r"(पक्का|confirm)\s?(हो\s?गया|कर\s?दिया)",
            r"\bbook\s?(kar\s?(diya|di|deti|deta)|ho\s?(gaya|gayi))\b",
            # Gujarati
            r"બુક\s?(કરી\s?(દીધ|દઉં\s?છું)|થઈ\s?ગ)",
            # Spanish, French, German, Portuguese
            r"\b(reservad[ao]|queda reservad)",
            r"\b(c'est |est )?réservée?\b",
            r"\bgebucht\b",
            r"\b(agendad[ao]|marcad[ao])\b",
        )
    ),
    re.IGNORECASE,
)


# Remove only the non-claim span so it cannot mask a second, false success.
_NON_CLAIM = re.compile(
    r"\b(?:time|slot|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|\d{1,2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?) (?:is|was) (?:already |fully |completely )?booked\b"
    r"|\b(?:we're |we are |is )?(?:fully|completely) booked\b|\bdouble-booked\b"
    r"|\b(?:would you like (?:me|us) to|shall (?:i|we)|can (?:i|we))"
    r" (?:get|have) (?:it|that|this|you) booked\b"
    r"|\b(?:esa|esta|la) hora ya está reservada\b"
    r"|\b(?:ce créneau est déjà réservé|dieser termin ist bereits gebucht"
    r"|esse horário já está marcado)\b",
    re.IGNORECASE,
)


def claims_a_booking(text: str) -> bool:
    """The reply claims a write. A question or occupied time can coexist with one."""
    normalized = text.replace("\u2019", "'")
    return bool(_BOOKED.search(_NON_CLAIM.sub("", normalized)))


def promises_a_lookup(text: str) -> bool:
    return bool(_PROMISE.search(text))


def asked_not_chose(text: str, offered: list[dict[str, Any]]) -> bool:
    """A question that names no time ("Do you have a follow-up tomorrow?") is not a choice
    of one. A time in it ("Can I come at 9?", an offered time as the server worded it) is."""
    words = " ".join(text.casefold().split())
    if not words.endswith(("?", "?")) or any(c.isdigit() for c in words):
        return False
    return not any(
        when and when in words
        for when in (" ".join(str(slot.get("when") or "").casefold().split()) for slot in offered)
    )


# An announcement is a line, not a sentence that also carries the answer.
ANNOUNCEMENT_WORDS = 14


def announces_lookup(text: str) -> bool:
    """A sentence that only says a lookup is about to happen."""
    return (
        promises_a_lookup(text)
        and "?" not in text
        and not any(c.isdigit() for c in text)
        and len(text.split()) <= ANNOUNCEMENT_WORDS
    )


def settles_a_time(text: str, offered: list[dict[str, Any]]) -> str | None:
    """The one offered time a reply speaks of as settled ("पक्का, आज सुबह सवा नौ बजे का रख
    लेते हैं।"), or None. Offering times, or asking about one, is not settling it.

    On 27 Oct a reply said that and nothing was booked: only book_appointment and the
    caller's yes book anything. The times are matched as the server worded them, so
    this works in every language.
    """
    if text.rstrip().endswith("?") or re.search(
        r"\b(?:is|was) (?:already booked|free|available|unavailable)\b", text, re.I
    ):
        return None
    said = " ".join(text.casefold().split())
    times = {
        when
        for slot in offered
        if (when := " ".join(str(slot.get("when") or "").casefold().split())) and when in said
    }
    return times.pop() if len(times) == 1 else None
