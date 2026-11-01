"""How a line is said: the feeling in the voice, in each speech provider's own terms.

Pace and the pause after a sentence work on every voice, and carry most of the feeling.
ElevenLabs also takes a stability for each sentence (lower is livelier), and Azure a
speaking style, which a voice without that style simply ignores. Bulbul v4 Flash has
neither: `temperature` is ignored there, and Sarvam's own pages disagree on whether it
takes `pitch`, so only pace is sent to it.

Each pace is a share of the platform's speaking speed, so a clinic's choice still holds.
"""

from dataclasses import dataclass

from app.conversation.state import Mood


@dataclass(frozen=True)
class Delivery:
    name: str
    pace: float = 1.0
    # Silence after a finished sentence, in seconds: the breath before the next one.
    beat: float = 0.0
    stability: float | None = None
    azure_style: str | None = None


NEUTRAL = Delivery("neutral")
WARM = Delivery("warm", stability=0.38, azure_style="friendly")
GENTLE = Delivery("gentle", pace=0.94, beat=0.3, stability=0.55, azure_style="empathetic")
STEADY = Delivery("steady", pace=0.97, beat=0.15, stability=0.6, azure_style="calm")
PATIENT = Delivery("patient", pace=0.92, beat=0.25, stability=0.5, azure_style="calm")
BRISK = Delivery("brisk", pace=1.07)
# An emergency: every word heard, no feeling in the way.
CLEAR = Delivery("clear", beat=0.2, stability=0.75, azure_style="calm")

_BY_MOOD = {
    Mood.PLEASED: WARM,
    Mood.HURRIED: BRISK,
    Mood.CONFUSED: PATIENT,
    Mood.UPSET: STEADY,
    Mood.WORRIED: GENTLE,
    Mood.SAD: GENTLE,
}


def for_mood(mood: Mood) -> Delivery:
    return _BY_MOOD.get(mood, NEUTRAL)


def paced(base: float, delivery: Delivery, low: float, high: float) -> float:
    """A provider's pace for this delivery, inside what the provider accepts."""
    return round(min(high, max(low, base * delivery.pace)), 2)
