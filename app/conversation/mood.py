"""How the caller seems to feel, read from their words, so the receptionist can answer
the person as well as the request.

Words and the way the call goes only, never the sound of a voice. The reading stays in
memory for the call (`ConversationState.mood_state`): it is an inference about a patient,
so it is neither stored nor shown. It changes how the receptionist talks and nothing she
does: safety, identity and booking never read it.

A feeling outlasts the sentence that showed it: someone who has just said their father
died is no less sad for answering "Tuesday, please". So each mood holds for some turns
after the last sign of it, and only a stronger feeling replaces it in the meantime.
"""

import re
from difflib import SequenceMatcher

from app.conversation.state import ConversationState, Mood
from app.languages import all_packs

# Strongest first: one sentence can show several, and the receptionist answers the deepest.
_ORDER = (
    Mood.SAD,
    Mood.WORRIED,
    Mood.UPSET,
    Mood.CONFUSED,
    Mood.HURRIED,
    Mood.PLEASED,
    Mood.NEUTRAL,
)
_STRENGTH = {mood: len(_ORDER) - place for place, mood in enumerate(_ORDER)}
# Turns a mood lasts after the last sign of it.
_HOLDS = {
    Mood.SAD: 6,
    Mood.WORRIED: 4,
    Mood.UPSET: 3,
    Mood.CONFUSED: 2,
    Mood.HURRIED: 3,
    Mood.PLEASED: 1,
}
# A thank-you from someone annoyed, confused or rushed means it has passed. Grief and
# worry do not pass with a polite word.
_EASES_WITH_THANKS = frozenset({Mood.UPSET, Mood.CONFUSED, Mood.HURRIED})
# Saying the same thing this many times running means the call is failing them. Once is
# usually a mishearing, which is not their mood.
UPSET_AFTER_REPEATS = 2
_SAME_WORDS = 0.85
_REPEAT_MIN_WORDS = 3


def _joined(field: str) -> re.Pattern[str]:
    parts = (getattr(item.feelings, field) for item in all_packs())
    return re.compile("|".join(parts), re.IGNORECASE)


# Every pack's words, for the caller who mixes languages.
_FEELINGS = {
    Mood.SAD: _joined("sad"),
    Mood.WORRIED: re.compile(
        "|".join(part for item in all_packs() for part in (item.feelings.worried, item.serious)),
        re.IGNORECASE,
    ),
    Mood.UPSET: _joined("upset"),
    Mood.CONFUSED: _joined("confused"),
    Mood.HURRIED: _joined("hurried"),
    Mood.PLEASED: _joined("pleased"),
}
_NOT_FEELING = _joined("not_feeling")


def heard_mood(text: str) -> Mood | None:
    """The strongest feeling these words show, if any."""
    words = _NOT_FEELING.sub(" ", text)
    for mood in _ORDER:
        pattern = _FEELINGS.get(mood)
        if pattern is not None and pattern.search(words):
            return mood
    return None


def _repeated(said: str, before: str | None) -> bool:
    if before is None or len(said.split()) < _REPEAT_MIN_WORDS:
        return False
    return SequenceMatcher(None, said.lower(), before.lower()).ratio() >= _SAME_WORDS


def _feel(state: ConversationState, mood: Mood) -> None:
    current = state.mood_state
    if mood != current.mood:
        current.mood, current.since_turn = mood, state.utterance_count
    current.seen_turn = state.utterance_count


def _ease(state: ConversationState) -> None:
    current = state.mood_state
    current.eased_from, current.mood = current.mood, Mood.NEUTRAL


def note_turn(state: ConversationState, said: str, before: str | None = None) -> None:
    """Take in what the caller just said; `before` is what they said the turn before."""
    current = state.mood_state
    if not current.enabled:
        return
    current.eased_from = current.comforted_with = None
    current.repeats = current.repeats + 1 if _repeated(said, before) else 0
    mood = heard_mood(said)
    if current.repeats >= UPSET_AFTER_REPEATS and (mood is None or mood is Mood.PLEASED):
        mood = Mood.UPSET
    if mood is Mood.PLEASED and current.mood in _EASES_WITH_THANKS:
        _ease(state)
    elif mood is not None and _STRENGTH[mood] >= _STRENGTH[current.mood]:
        _feel(state, mood)
    elif (
        current.mood is not Mood.NEUTRAL
        and state.utterance_count - current.seen_turn > _HOLDS[current.mood]
    ):
        _ease(state)


def note_reading(state: ConversationState, feeling: str) -> None:
    """The quick model's reading of the same words, which arrives during the reply, for
    what no word list holds. It can deepen a mood but never clear one."""
    current = state.mood_state
    mood = Mood(feeling)
    if current.enabled and mood is not Mood.NEUTRAL and _STRENGTH[mood] > _STRENGTH[current.mood]:
        _feel(state, mood)


def fresh(state: ConversationState) -> bool:
    """This turn is the one in which the mood began."""
    current = state.mood_state
    return current.current is not Mood.NEUTRAL and current.since_turn == state.utterance_count
