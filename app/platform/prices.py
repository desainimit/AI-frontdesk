"""What each provider charges for what a call or text uses, beside the AI model.

List prices for pay-as-you-go accounts, read from each provider's own pricing page on
2026-11-04 (Azure: Microsoft's retail price API, East US). A volume discount or a
contract changes the real bill; these are what a new account pays. The AI model's own
price lives with the models (app/ai/llm/models.py) and OpenRouter reports it per request.

Each price is in the currency the provider bills in. Sarvam bills in rupees; those
amounts are kept in rupees and turned into dollars only for display, at the rate the
platform administrators set (platform_settings.rupees_per_dollar).

A use with no price here is counted but left unpriced, never guessed: a Twilio number
outside the US and Canada, or a model added later. The screens say so.

Sources:
  deepgram.com/pricing              streaming per minute, billed per second
  elevenlabs.io/pricing/api         per 1,000 characters, the same on every plan
  sarvam.ai/api-pricing             speech per minute, voices per 10,000 characters
  prices.azure.com (S1, eastus)     speech per hour, neural voices per 1M characters
  twilio.com/en-us/voice/pricing/us per minute, each started minute billed whole
  twilio.com/en-us/sms/pricing/us   per segment, plus a carrier fee per segment
"""

import math
from dataclasses import dataclass
from datetime import date
from typing import Literal

Currency = Literal["USD", "INR"]
# What platform_settings starts with: the European Central Bank's rate of 2026-11-04.
DEFAULT_RUPEES_PER_DOLLAR = 94.64


@dataclass(frozen=True)
class Rate:
    """`amount` per `per` units; `until` ends a launch price, then `after` applies."""

    amount: float
    per: float
    currency: Currency = "USD"
    until: date | None = None
    after: float | None = None

    def cost(self, units: float, on: date) -> float:
        amount = self.amount
        if self.until is not None and self.after is not None and on > self.until:
            amount = self.after
        return units * amount / self.per


# Speech recognition, per second of audio sent.
RECOGNITION: dict[str, Rate] = {
    "deepgram:nova-3": Rate(0.0077, 60),
    "deepgram:nova-3:multi": Rate(0.0092, 60),
    # Older deployments keep Nova-2 at $0.35 an hour.
    "deepgram:nova-2": Rate(0.35, 3600),
    "deepgram:flux": Rate(0.0077, 60),
    "deepgram:flux:multi": Rate(0.0078, 60),
    "sarvam": Rate(0.49, 60, "INR"),
    "azure_speech": Rate(1.00, 3600),
}

# Voices, per character spoken.
VOICES: dict[str, Rate] = {
    "elevenlabs:flash": Rate(0.04, 1000),
    "elevenlabs:multilingual": Rate(0.08, 1000),
    # Half price until 12 November 2026, then ₹20 per 10,000 characters.
    "sarvam:bulbul:v4-flash": Rate(10, 10_000, "INR", date(2026, 11, 12), 20),
    "sarvam:bulbul:v3": Rate(30, 10_000, "INR"),
    "azure_speech": Rate(15.00, 1_000_000),
}

# Twilio, per started minute of a call. The line's price is known for US and Canadian
# numbers; sending the call's audio to this service is charged wherever the number is.
PHONE: dict[str, Rate] = {
    "twilio:local": Rate(0.0085, 1),
    "twilio:toll_free": Rate(0.0220, 1),
    "twilio:stream": Rate(0.0044, 1),
}
TOLL_FREE_PREFIXES = ("+1800", "+1833", "+1844", "+1855", "+1866", "+1877", "+1888")

# Twilio, per text segment from a US or Canadian number. The carrier fee depends on
# the recipient's carrier ($0.0035 to $0.0050); $0.0042 is Twilio's "all other carriers".
TEXT_SEGMENT = 0.0083 + 0.0042

Kind = Literal["recognition", "voice", "phone"]
_TABLES: dict[str, dict[str, Rate]] = {"recognition": RECOGNITION, "voice": VOICES, "phone": PHONE}


def recognition_key(vendor: str, model: str = "", language: str = "") -> str:
    if vendor == "deepgram":
        base = "flux" if model.startswith("flux") else model
        multi = language == "multi" or model.endswith("-multi")
        return f"deepgram:{base}:multi" if multi and base != "nova-2" else f"deepgram:{base}"
    return vendor


def voice_key(vendor: str, model: str = "") -> str:
    if vendor == "elevenlabs":
        quick = "flash" in model or "turbo" in model
        return "elevenlabs:flash" if quick else "elevenlabs:multilingual"
    if vendor == "sarvam":
        return f"sarvam:{model}"
    return vendor


def price(kind: str, key: str, units: float, on: date) -> tuple[float, Currency] | None:
    """What `units` cost on that day, in the provider's currency; None when unknown."""
    rate = _TABLES.get(kind, {}).get(key)
    return None if rate is None else (rate.cost(units, on), rate.currency)


def phone_lines(number: str, seconds: float) -> list[tuple[str, int]]:
    """What Twilio bills for one call to `number`: (price key, started minutes).

    "twilio:other" is a line outside the US and Canada, counted but not priced.
    """
    minutes = math.ceil(max(seconds, 0) / 60)
    if minutes == 0:
        return []
    if not number.startswith("+1"):
        line = "twilio:other"
    elif number.startswith(TOLL_FREE_PREFIXES):
        line = "twilio:toll_free"
    else:
        line = "twilio:local"
    return [(line, minutes), ("twilio:stream", minutes)]


def text_segments(body: str) -> int:
    """How many billed segments a text is: 160 plain characters, 70 with any other."""
    plain = all(ord(char) < 128 for char in body)
    single, part = (160, 153) if plain else (70, 67)
    return 1 if len(body) <= single else math.ceil(len(body) / part)


def text_cost(recipient: str, segments: int) -> float | None:
    """Twilio prices a text by where it goes; only US and Canadian numbers are known."""
    return segments * TEXT_SEGMENT if recipient.startswith("+1") else None


def dollars(amount: float, currency: Currency, rupees_per_dollar: float) -> float:
    return amount / rupees_per_dollar if currency == "INR" else amount
