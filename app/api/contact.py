"""Public contact form. SMTP acceptance is never an appointment reservation."""

import asyncio
from datetime import UTC, date, datetime, time
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Body, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.dependencies import get_resources
from app.core.errors import ApplicationError
from app.core.security.rate_limit import enforce_rate_limit
from app.core.settings import Settings
from app.identity.mail import send_smtp
from app.identity.schemas import EMAIL_PATTERN

router = APIRouter(prefix="/api/v1", tags=["contact"])
# Same public inbox as the website's mailto fallback. Never use visitor input in headers.
CONTACT_INBOX = "hello@stackfolks.com"
Line = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")]


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)
    name: Line
    email: str = Field(max_length=254, pattern=EMAIL_PATTERN)


class Inquiry(Contact):
    kind: Literal["inquiry"]
    category: Literal["Product", "Pricing", "Integrations", "Partnerships", "Other"]
    message: str = Field(min_length=1, max_length=2000)


class Demo(Contact):
    kind: Literal["demo"]
    phone: str = Field(max_length=32, pattern=r"^\+?(?:[ ().-]*[0-9]){7,15}[ ().-]*$")
    business: Line
    industry: Line
    size: Literal["1", "2-10", "11-50", "51-200", "201+"]
    calls: Literal["Under 100", "100-499", "500-999", "1,000+", "Not sure"]
    languages: Line
    calendar: Line
    preferred_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    preferred_time: str = Field(pattern=r"^\d{2}:\d{2}$")
    timezone: Line
    requirements: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def future_preference(self) -> "Demo":
        try:
            zone = ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            raise ValueError("Unknown time zone") from None
        local = datetime.combine(
            date.fromisoformat(self.preferred_date), time.fromisoformat(self.preferred_time)
        )
        instant = local.replace(tzinfo=zone).astimezone(UTC)
        if instant <= datetime.now(UTC) or instant.astimezone(zone).replace(tzinfo=None) != local:
            raise ValueError("Choose a valid future local time")
        return self


class ContactUnavailable(ApplicationError):
    status_code = 503
    code = "contact_unavailable"
    public_message = "We could not confirm delivery. Please email us directly."


@router.post("/contact")
async def submit_contact(
    request: Request, command: Annotated[Demo | Inquiry, Body(discriminator="kind")]
) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    if not settings.mail_enabled:
        raise ContactUnavailable()
    redis = get_resources(request).redis
    # All visitors share the web proxy. Bound the inbox as well as each sender.
    for scope, identity, limit in (
        ("contact-sender", command.email.casefold(), 4),
        ("contact-inbox", CONTACT_INBOX, 60),
    ):
        await enforce_rate_limit(
            redis,
            enabled=request.app.state.rate_limits,
            scope=scope,
            identity=identity,
            limit=limit,
            window_seconds=3600,
        )
    title = "Demo request" if isinstance(command, Demo) else "General inquiry"
    lines = [
        f"{key.replace('_', ' ').capitalize()}: {value}"
        for key, value in command.model_dump(exclude={"kind"}).items()
        if value
    ]
    payload = {"to": CONTACT_INBOX, "subject": f"Voxteron | {title}", "body": "\n".join(lines)}
    try:
        await asyncio.to_thread(send_smtp, settings, payload, str(uuid4()))
    except (OSError, ValueError) as exc:
        raise ContactUnavailable() from exc
    return {"status": "submitted"}
