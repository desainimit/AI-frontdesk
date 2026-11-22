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


# Who someone is to the caller, said without "my" (call 23 Nov: "माता जी", "mothers").
RELATIONS = frozenset(
    [
        "mother",
        "mothers",
        "mom",
        "moms",
        "mum",
        "mummy",
        "mama",
        "father",
        "dad",
        "daddy",
        "papa",
        "son",
        "daughter",
        "wife",
        "husband",
        "child",
        "kid",
        "kids",
        "children",
        "baby",
        "brother",
        "sister",
        "grandmother",
        "grandma",
        "granny",
        "grandfather",
        "grandpa",
        "parents",
        "parent",
        "aunt",
        "auntie",
        "uncle",
        "माँ",
        "मां",
        "माता",
        "माताजी",
        "मम्मी",
        "मम्मीजी",
        "मदर",
        "पापा",
        "पापाजी",
        "पिता",
        "पिताजी",
        "बेटा",
        "बेटे",
        "बेटी",
        "पत्नी",
        "बीवी",
        "पति",
        "भाई",
        "बहन",
        "दीदी",
        "दादी",
        "दादा",
        "नानी",
        "नाना",
        "सास",
        "ससुर",
        "बच्चा",
        "बच्चे",
        "बच्ची",
        "वाइफ",
        "हसबैंड",
        "maa",
        "mata",
        "mataji",
        "mummy",
        "mammi",
        "pita",
        "pitaji",
        "beta",
        "bete",
        "beti",
        "patni",
        "biwi",
        "pati",
        "behen",
        "behan",
        "didi",
        "dadi",
        "dada",
        "nani",
        "nana",
        "saas",
        "sasur",
        "bachcha",
        "bachche",
        "bacchi",
        "મા",
        "મમ્મી",
        "બા",
        "માતાજી",
        "પપ્પા",
        "પિતા",
        "બાપુજી",
        "દીકરો",
        "દીકરા",
        "દીકરી",
        "પત્ની",
        "પતિ",
        "ભાઈ",
        "બહેન",
        "દાદી",
        "દાદા",
        "નાની",
        "નાના",
        "સાસુ",
        "સસરા",
        "છોકરો",
        "છોકરી",
        "બાળક",
    ]
)
# Said around a relation, never a name on their own.
_AROUND = frozenset(
    [
        "my",
        "our",
        "मेरी",
        "मेरे",
        "मेरा",
        "हमारी",
        "हमारे",
        "meri",
        "mere",
        "mera",
        "hamari",
        "hamare",
        "મારી",
        "મારા",
        "મારું",
        "અમારી",
        "अमारा",
        "જી",
        "जी",
        "ji",
        "jee",
        "को",
        "ko",
    ]
)
_WORDS = re.compile(r"[\wऀ-૿]+")


def _relation_words(text: str) -> list[str]:
    return [word.casefold() for word in _WORDS.findall(_plain(text))]


def for_someone_else(text: str, language: str) -> bool:
    pattern = _pattern(language)
    if pattern and pattern.search(_plain(text)):
        return True
    return any(word in RELATIONS for word in _relation_words(text))


def only_a_relation(name: str, language: str) -> bool:
    """Whether the name is only who they are to the caller ("my mother", "मेरी माँ",
    "माता जी"): no one's own name is in it."""
    pattern = _pattern(language)
    plain = pattern.sub(" ", _plain(name)) if pattern else _plain(name)
    words = _relation_words(plain)
    said_relation = bool(pattern and pattern.search(_plain(name))) or any(
        word in RELATIONS for word in words
    )
    return said_relation and all(
        word in RELATIONS or word in _AROUND or word in _LEFTOVER for word in words
    )
