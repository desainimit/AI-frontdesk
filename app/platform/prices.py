"""What each provider charges for what a call or text uses, beside the AI model.

List prices for pay-as-you-go accounts, read from each provider's own pricing page on
2026-11-04 (Azure: Microsoft's retail price API, East US). A volume discount or a
contract changes the real bill; these are what a new account pays. The AI model's own
price lives with the models (app/ai/llm/models.py) and OpenRouter reports it per request.

Each price is in the currency the provider bills in. Sarvam bills in rupees; those
amounts are kept in rupees and turned into dollars only for display, at the rate the
platform administrators set (platform_settings.rupees_per_dollar).

A use with no price here is counted but left unpriced, never guessed: a model added
later, or a Twilio use outside the US and Canada until Twilio's own price for it is
read. Twilio call legs, texts and number rental are list-priced only until then:
app/platform/reconcile.py reads what Twilio actually charged and replaces the estimate.

Sources:
  deepgram.com/pricing              streaming per minute, billed per second
  elevenlabs.io/pricing/api         per 1,000 characters, the same on every plan
  sarvam.ai/api-pricing             speech per minute, voices per 10,000 characters
  prices.azure.com (S1, eastus)     speech per hour, neural voices per 1M characters
  twilio.com/en-us/voice/pricing/us per minute, each started minute billed whole
  twilio.com/en-us/sms/pricing/us   per segment, plus a carrier fee per segment
  ai.google.dev/pricing             Gemini Embedding 2, per 1M input tokens (2026-11-18)
  openrouter.ai                     text-embedding-3-small, per 1M input tokens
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

# Twilio's monthly number rental, used only when its pricing service cannot be reached.
NUMBER_MONTHLY: dict[str, Rate] = {
    "twilio:number:US:local": Rate(1.15, 1),
    "twilio:number:US:toll free": Rate(2.15, 1),
    "twilio:number:CA:local": Rate(1.15, 1),
    "twilio:number:CA:toll free": Rate(2.15, 1),
}

# Document search, per input token. Gemini does not report the tokens of an embedding;
# they are counted as a quarter of the characters sent (estimate).
EMBEDDINGS: dict[str, Rate] = {
    "gemini:gemini-embedding-2": Rate(0.20, 1_000_000),
    "openrouter:openai/text-embedding-3-small": Rate(0.02, 1_000_000),
}

Kind = Literal["recognition", "voice", "phone", "text", "number", "embeddings"]
_TABLES: dict[str, dict[str, Rate]] = {
    "recognition": RECOGNITION,
    "voice": VOICES,
    "phone": PHONE,
    "embeddings": EMBEDDINGS,
}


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


def started_minutes(seconds: float) -> int:
    """Twilio bills a call leg and a stream by each started minute."""
    return math.ceil(max(seconds, 0) / 60)


def line_key(number: str) -> str:
    """The price key of a call to `number`; "twilio:other" outside the US and Canada,
    priced once Twilio says what it charged."""
    if not number.startswith("+1"):
        return "twilio:other"
    return "twilio:toll_free" if number.startswith(TOLL_FREE_PREFIXES) else "twilio:local"


def phone_lines(number: str, seconds: float) -> list[tuple[str, int]]:
    """What Twilio bills for one call to `number`: (price key, started minutes), for the
    line and for the audio stream that ran as long."""
    minutes = started_minutes(seconds)
    if minutes == 0:
        return []
    return [(line_key(number), minutes), ("twilio:stream", minutes)]


def text_segments(body: str) -> int:
    """How many billed segments a text is: 160 plain characters, 70 with any other."""
    plain = all(ord(char) < 128 for char in body)
    single, part = (160, 153) if plain else (70, 67)
    return 1 if len(body) <= single else math.ceil(len(body) / part)


def text_cost(number: str, segments: int) -> float | None:
    """Twilio's list price for a text: by the recipient's country when sent, by the
    clinic number's when received. Only US and Canadian numbers are known here."""
    return segments * TEXT_SEGMENT if number.startswith("+1") else None


def text_key(direction: Literal["in", "out"], number: str) -> str:
    known = number.startswith("+1")
    return f"twilio:sms:{direction}" + ("" if known else ":other")


# Country of a number, for Twilio's pricing service; only where clinics are served.
_COUNTRIES = (
    ("+1", "US"),
    ("+91", "IN"),
    ("+44", "GB"),
    ("+61", "AU"),
    ("+971", "AE"),
    ("+65", "SG"),
    ("+49", "DE"),
    ("+33", "FR"),
    ("+34", "ES"),
    ("+351", "PT"),
)


def number_country(number: str) -> str | None:
    for prefix, country in sorted(_COUNTRIES, key=lambda item: -len(item[0])):
        if number.startswith(prefix):
            return country
    return None


def number_type(number: str) -> str:
    """Twilio's name for the kind of number: "toll free" or "local"."""
    toll_free = number.startswith(TOLL_FREE_PREFIXES) or number.startswith("+911800")
    return "toll free" if toll_free else "local"


def embedding_key(provider: str, model: str) -> str:
    return f"{provider}:{model}"


def dollars(amount: float, currency: Currency, rupees_per_dollar: float) -> float:
    return amount / rupees_per_dollar if currency == "INR" else amount
