import re
from collections.abc import AsyncIterator
from xml.sax.saxutils import escape, quoteattr

import httpx
from pydantic import SecretStr

from app.core.settings import SpeakingSpeed
from app.languages import known
from app.languages import language as registry_language
from app.voice.http import retry_after_seconds
from app.voice.tts.base import (
    TTSPermanentError,
    TTSRateLimitError,
    TTSTimeoutError,
    TTSTransientError,
)
from app.voice.tts.delivery import NEUTRAL, Delivery
from app.voice.tts.speed import AZURE_RATE


def _rate(base: str, delivery: Delivery) -> str:
    """The <prosody rate> for this delivery, as a share of the voice's own pace."""
    if delivery.pace == 1.0:
        return base
    percent = round(((100 + int(base.rstrip("%") or 0)) * delivery.pace) - 100)
    return f"{percent:+d}%" if percent else ""


class AzureTTSProvider:
    """Fallback Azure Cognitive Services Text-to-Speech streaming provider."""

    def __init__(
        self,
        speech_key: SecretStr,
        region: str = "eastus",
        *,
        default_voice: str = "en-US-JennyNeural",
        hindi_voice: str = "hi-IN-SwaraNeural",
        speed: SpeakingSpeed = "normal",
        output_format: str = "raw-8khz-16bit-mono-pcm",
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._speech_key = speech_key
        self.region = region
        self.default_voice = default_voice
        self.hindi_voice = hindi_voice
        self.speed: SpeakingSpeed = speed
        self.output_format = output_format
        self.timeout_seconds = timeout_seconds
        self._client = client
        self._owns_client = client is None

    @property
    def name(self) -> str:
        return "azure"

    @property
    def voice_key(self) -> str:
        """What decides how a phrase sounds, for reusing audio already made."""
        # The pace itself, so audio made at an earlier pace is never replayed.
        return f"azure:{AZURE_RATE[self.speed] or '0%'}"

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def synthesize(
        self,
        text: str,
        voice_id: str | None = None,
        *,
        language: str | None = None,
        delivery: Delivery = NEUTRAL,
    ) -> AsyncIterator[bytes]:
        secret = self._speech_key.get_secret_value()
        if not secret:
            raise TTSPermanentError("Azure Speech key is not configured")
        if not text.strip():
            return

        if language and not known(language):
            raise TTSPermanentError("No speech voice is configured for this language")
        entry = registry_language(language or "en")
        # The connection's own voices for English and Hindi; the registry's natural
        # voice for every other language, in the accent of the English voice's country.
        selected_voice = (
            self.default_voice
            if entry.family == "en"
            else self.hindi_voice
            if entry.family == "hi"
            else entry.azure_voice()
        )
        target_voice = voice_id or selected_voice
        match = re.match(r"^([a-z]{2,3}-[A-Z]{2})-", target_voice)
        voice_locale = match.group(1) if match else "en-US"
        url = f"https://{self.region}.tts.speech.microsoft.com/cognitiveservices/v1"
        headers = {
            "Ocp-Apim-Subscription-Key": secret,
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": self.output_format,
            "User-Agent": "ai-frontdesk",
        }
        # Escape XML characters in speech text
        escaped = escape(text)
        rate = _rate(AZURE_RATE[self.speed], delivery)
        if rate:
            escaped = f"<prosody rate={quoteattr(rate)}>{escaped}</prosody>"
        if delivery.azure_style:
            # A voice without this style ignores the element and speaks as usual.
            style = quoteattr(delivery.azure_style)
            escaped = f"<mstts:express-as style={style}>{escaped}</mstts:express-as>"
        ssml = (
            "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' "
            f"xmlns:mstts='https://www.w3.org/2001/mstts' xml:lang={quoteattr(voice_locale)}>"
            f"<voice xml:lang={quoteattr(voice_locale)} name={quoteattr(target_voice)}>"
            f"{escaped}</voice>"
            f"</speak>"
        )

        client = self._get_client()
        try:
            async with client.stream(
                "POST",
                url,
                headers=headers,
                content=ssml.encode("utf-8"),
                timeout=self.timeout_seconds,
            ) as response:
                if response.status_code == 429:
                    retry_after = retry_after_seconds(response.headers.get("retry-after"))
                    raise TTSRateLimitError(retry_after=retry_after)
                if response.status_code in (401, 403):
                    raise TTSPermanentError("Azure Speech TTS authentication failed")
                if response.status_code >= 500:
                    raise TTSTransientError(f"Azure Speech returned {response.status_code}")
                if response.status_code >= 400:
                    raise TTSPermanentError(
                        f"Azure Speech rejected request with {response.status_code}"
                    )

                async for chunk in response.aiter_bytes(chunk_size=1024):
                    if chunk:
                        yield chunk
        except httpx.TimeoutException as exc:
            raise TTSTimeoutError("Azure Speech TTS timed out") from exc
        except httpx.RequestError as exc:
            raise TTSTransientError("Azure Speech connection error") from exc

    async def health(self) -> bool:
        return bool(self._speech_key.get_secret_value() and self.region)
