"""What a clinic can change about how it works, one section per settings page."""

import re
from datetime import date, datetime, time
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from app.ai.catalog import APPOINTMENT_TOOLS, SAFE_READ_TOOLS, SUPPORT_TOOLS
from app.calls.verification import VerificationPolicy
from app.conversation.locales import LanguagePolicy
from app.languages import as_speaker, family, known, normalize, pack
from app.settings.industries import SALON_TEMPLATES, BusinessType

# A greeting's places for the assistant's name and the clinic's.
ASSISTANT, CLINIC = "{assistant}", "{clinic}"
PERSONA_NAME = r"^[^\n{}<>]*$"

TEMPLATE_VARIABLES = frozenset(
    {
        "patient_name",
        "starts_at",
        "clinic_name",
        "provider_name",
        "service_name",
        "appointment_number",
    }
)


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ClinicSettings(Section):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    email: str = Field(default="", max_length=254, pattern=r"^(|[^\s@]+@[^\s@]+\.[^\s@]+)$")
    phone: str = Field(default="", max_length=20, pattern=r"^(|\+[1-9][0-9]{7,14})$")
    address: str = Field(default="", max_length=1000)
    timezone: str = "Asia/Kolkata"
    website: str = Field(default="", max_length=500, pattern=r"^(https://[^\s]+)?$")

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Select an IANA time zone") from None
        return value


class OpeningWindow(Section):
    weekday: int = Field(ge=0, le=6)  # 0 is Monday
    opens: time
    closes: time

    @model_validator(mode="after")
    def valid_window(self) -> "OpeningWindow":
        if self.opens.tzinfo is not None or self.closes.tzinfo is not None:
            raise ValueError("Opening hours are local times without a UTC offset")
        if self.opens >= self.closes:
            raise ValueError("Closing time must be after opening time")
        return self


class HoursSettings(Section):
    windows: list[OpeningWindow] = Field(default_factory=list[OpeningWindow], max_length=42)
    holidays: list[date] = Field(default_factory=list[date], max_length=366)
    after_hours: Literal["answer_only", "callback", "transfer"] = "answer_only"

    @model_validator(mode="after")
    def nonoverlapping(self) -> "HoursSettings":
        for day in range(7):
            windows = sorted((w for w in self.windows if w.weekday == day), key=lambda w: w.opens)
            if any(a.closes > b.opens for a, b in pairwise(windows)):
                raise ValueError("Opening hours on the same day cannot overlap")
        if len(set(self.holidays)) != len(self.holidays):
            raise ValueError("Each holiday can be listed once")
        return self


class ReceptionistSettings(Section):
    greeting: str = Field(min_length=1, max_length=1000)
    tone: Literal["professional", "friendly", "concise"] = "friendly"
    # The assistant's name, said in the greeting and whenever a caller asks; empty, it
    # does not use one. A greeting says it where it has "{assistant}".
    persona_name: str = Field(default="", max_length=40, pattern=PERSONA_NAME)
    # The name as written in the clinic's other languages ("प्रिया"), by language code;
    # a language without its own says persona_name.
    persona_names: dict[str, str] = Field(default_factory=dict[str, str], max_length=8)
    # How the assistant speaks of itself where a language marks it ("सकती"/"सकता").
    # Match it to the voice.
    persona_gender: Literal["female", "male"] = "female"
    # Say at the start of every call that this is the clinic's AI assistant.
    disclose_ai: bool = False
    # An ElevenLabs voice for this clinic; empty, the voice connection's own voice.
    voice_id: str = Field(default="", pattern=r"^([A-Za-z0-9]{20})?$")
    instructions: str = Field(default="", max_length=4000)
    unknown_answer: str = Field(min_length=1, max_length=1000)
    # What the receptionist may do on its own; everything else is passed to staff.
    can_book: bool = True
    can_answer_from_knowledge: bool = True
    languages: LanguagePolicy = Field(
        default_factory=lambda: LanguagePolicy(default_language="en", enabled_languages=["en"])
    )
    # The greeting and the "I don't know" line in the clinic's other languages, by
    # language code. `greeting` and `unknown_answer` are in its main language; a
    # language without its own here uses the product's wording for it.
    greetings: dict[str, str] = Field(default_factory=dict[str, str], max_length=8)
    unknown_answers: dict[str, str] = Field(default_factory=dict[str, str], max_length=8)

    @field_validator("greetings", "unknown_answers")
    @classmethod
    def by_language(cls, values: dict[str, str]) -> dict[str, str]:
        return _by_language(values)

    @field_validator("persona_names")
    @classmethod
    def names_by_language(cls, values: dict[str, str]) -> dict[str, str]:
        names = _by_language(values)
        if any(len(name) > 40 or not re.fullmatch(PERSONA_NAME, name) for name in names.values()):
            raise ValueError("Keep each name under 40 characters, on one line, without { } < >")
        return names

    @model_validator(mode="after")
    def named_greeting(self) -> "ReceptionistSettings":
        greetings = (self.greeting, *self.greetings.values())
        if not self.persona_name and any(ASSISTANT in text for text in greetings):
            raise ValueError("Give the assistant a name to use {assistant} in a greeting")
        if self.persona_names and not self.persona_name:
            raise ValueError("Give the assistant a name before its name in other languages")
        return self

    def name_in(self, language: str) -> str:
        """The assistant's name as written in `language`; empty when it has none."""
        return self.persona_names.get(normalize(language)) or self.persona_name

    def greeting_in(self, language: str, clinic_name: str) -> str:
        """The greeting in `language`, with the assistant's name and the clinic's in it."""
        text = self._in(language, self.greeting, self.greetings, "greeting", clinic_name)
        return text.replace(ASSISTANT, self.name_in(language)).replace(CLINIC, clinic_name)

    def disclosure_in(self, language: str) -> str | None:
        """That this is the clinic's AI assistant, when the clinic says so on every call."""
        if not self.disclose_ai:
            return None
        return as_speaker(pack(language).messages["ai_disclosure"], language, self.persona_gender)

    def unknown_answer_in(self, language: str, clinic_name: str) -> str:
        return self._in(
            language, self.unknown_answer, self.unknown_answers, "unknown_answer", clinic_name
        )

    def _in(self, language: str, main: str, own: dict[str, str], key: str, clinic_name: str) -> str:
        code = normalize(language)
        if own.get(code):
            return own[code]
        if family(code) == family(self.languages.default_language) and code == normalize(
            self.languages.default_language
        ):
            return main
        if key == "greeting" and self.persona_name:
            # The product's wording that gives the name, in the assistant's own words.
            named = as_speaker(pack(code).clinic_texts["greeting_named"], code, self.persona_gender)
            return named.format(clinic=clinic_name, assistant=self.name_in(code))
        return pack(code).clinic_texts[key].format(clinic=clinic_name)

    @property
    def allowed_tools(self) -> frozenset[str]:
        tools = set(SAFE_READ_TOOLS | SUPPORT_TOOLS)
        if not self.can_answer_from_knowledge:
            tools.discard("get_knowledge")
        if self.can_book:
            tools |= APPOINTMENT_TOOLS
        return frozenset(tools)


class TransferTarget(Section):
    """Somewhere a caller can be put through to: the front desk, billing, an on-call line."""

    name: str = Field(min_length=1, max_length=60, pattern=r"^[^\n{}<>]*$")
    number: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")
    # What callers should be put through here for; the receptionist chooses by this.
    description: str = Field(default="", max_length=200, pattern=r"^[^\n{}<>]*$")
    # "open": only while the clinic is open; "closed": only outside opening hours, as for
    # an on-call line; "always": either.
    when: Literal["always", "open", "closed"] = "always"


class CallSettings(Section):
    enabled: bool = True
    max_duration_minutes: int = Field(default=20, ge=1, le=60)
    # Where a caller who asks for a person can be put through, first one by default;
    # empty means no transfers. The receptionist always asks the caller first.
    transfer_targets: list[TransferTarget] = Field(
        default_factory=list[TransferTarget], max_length=10
    )

    @model_validator(mode="before")
    @classmethod
    def single_number(cls, value: object) -> object:
        # Settings saved before several targets existed had one number.
        if not isinstance(value, dict):
            return value
        data = cast(dict[str, Any], value).copy()
        if "transfer_number" in data:
            number = data.pop("transfer_number")
            if number and not data.get("transfer_targets"):
                data["transfer_targets"] = [{"name": "the front desk", "number": number}]
        return data

    @model_validator(mode="after")
    def distinct_names(self) -> "CallSettings":
        names = [target.name.casefold() for target in self.transfer_targets]
        if len(set(names)) != len(names):
            raise ValueError("Each transfer target needs its own name")
        return self


class ClassTime(Section):
    weekday: int = Field(ge=0, le=6, strict=True)
    starts: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][05]$")


class BookingOverride(Section):
    scope: Literal["location", "provider", "service"]
    target_id: UUID
    cancellation_notice_minutes: int | None = Field(default=None, ge=0, le=43200)
    rescheduling_enabled: bool | None = None
    start_interval_minutes: int | None = Field(default=None, ge=5, le=240, multiple_of=5)
    minimum_notice_minutes: int | None = Field(default=None, ge=0, le=43200)
    booking_horizon_days: int | None = Field(default=None, ge=1, le=365)
    extra_minutes: int | None = Field(default=None, ge=0, le=240, multiple_of=5)
    staff_only: bool = False
    booking_question: str = Field(default="", max_length=240)
    class_times: list[ClassTime] = Field(default_factory=list[ClassTime], max_length=84)
    class_capacity: int | None = Field(default=None, ge=2, le=52)

    @model_validator(mode="after")
    def seats_require_service(self) -> "BookingOverride":
        if self.class_capacity and self.scope != "service":
            raise ValueError("Set class capacity on a service")
        if self.class_times and not self.class_capacity:
            raise ValueError("Set a class capacity before setting a timetable")
        if len({(item.weekday, item.starts) for item in self.class_times}) != len(self.class_times):
            raise ValueError("List each class start once")
        return self


class ServiceRequirement(Section):
    service_id: UUID
    prior_service_id: UUID
    minimum_days: int = Field(default=0, ge=0, le=3650)
    valid_days: int | None = Field(default=None, ge=1, le=3650)

    @model_validator(mode="after")
    def valid_interval(self) -> "ServiceRequirement":
        if self.service_id == self.prior_service_id:
            if not self.minimum_days or self.valid_days is not None:
                raise ValueError("For a repeat interval, set only a positive minimum gap")
        elif self.valid_days is not None and self.valid_days <= self.minimum_days:
            raise ValueError("Validity must be longer than the minimum gap")
        return self


class ResourcePool(Section):
    name: str = Field(min_length=1, max_length=80)
    capacity: int = Field(ge=1, le=100)
    services: list[UUID] = Field(min_length=1, max_length=100)


class SessionPack(Section):
    name: str = Field(min_length=1, max_length=80)
    service_id: UUID
    price_id: str = Field(pattern=r"^price_[a-zA-Z0-9]{1,100}$")
    credits: int = Field(ge=1, le=500)
    valid_days: int = Field(ge=1, le=3650)
    enabled: bool = True
    debit_no_show: bool = False
    kind: Literal["package", "membership", "deposit"] = "package"
    allow_promotions: bool = False
    allow_refunds: bool = False
    rollover_limit: int = Field(default=0, ge=0, le=500)
    additional_services: list[UUID] = Field(default_factory=list[UUID], max_length=40)

    @model_validator(mode="after")
    def valid_terms(self) -> "SessionPack":
        if self.rollover_limit and self.kind != "membership":
            raise ValueError("Only memberships can roll over credits")
        if self.kind == "membership" and self.allow_refunds:
            raise ValueError("Membership refunds require review in Stripe")
        if self.kind == "deposit" and (
            self.credits != 1 or self.additional_services or self.debit_no_show
        ):
            raise ValueError("A deposit applies to a single appointment")
        if len({self.service_id, *self.additional_services}) != 1 + len(self.additional_services):
            raise ValueError("Choose each included service once")
        return self


class SchedulingSettings(Section):
    # Used when a booking names no appointment type.
    default_appointment_minutes: int = Field(default=30, ge=5, le=240, multiple_of=5)
    start_interval_minutes: int | None = Field(default=None, ge=5, le=240, multiple_of=5)
    minimum_notice_minutes: int = Field(default=60, ge=0, le=43200)
    booking_horizon_days: int = Field(default=60, ge=1, le=365)
    cancellation_notice_minutes: int = Field(default=120, ge=0, le=43200)
    rescheduling_enabled: bool = True
    # New patients (callers, and family they book for) are asked their date of birth.
    ask_date_of_birth: bool = False
    waitlist_enabled: bool | None = None
    successive_offers: bool = False
    offer_minutes: int = Field(default=30, ge=5, le=1440)
    offer_recipients: int = Field(default=3, ge=1, le=10)
    waitlist_priority: Literal["oldest", "earliest_deadline", "staff"] = "oldest"
    waitlist_prefer_whatsapp: bool = False
    walk_ins_enabled: bool = True
    recurrence_enabled: bool = True
    max_occurrences: int = Field(default=12, ge=2, le=52)
    linked_bookings_enabled: bool = False
    customer_term: str = Field(default="", max_length=40)
    staff_term: str = Field(default="", max_length=40)
    service_term: str = Field(default="", max_length=40)
    packs: list[SessionPack] = Field(default_factory=list[SessionPack], max_length=40)
    overrides: list[BookingOverride] = Field(default_factory=list[BookingOverride], max_length=100)
    requirements: list[ServiceRequirement] = Field(
        default_factory=list[ServiceRequirement], max_length=100
    )
    resources: list[ResourcePool] = Field(default_factory=list[ResourcePool], max_length=40)

    @model_validator(mode="after")
    def unique_rules(self) -> "SchedulingSettings":
        dependencies = {(item.service_id, item.prior_service_id) for item in self.requirements}
        if len(dependencies) != len(self.requirements):
            raise ValueError("Use one rule per pair of services")
        graph = TopologicalSorter[UUID]()
        for service, prior in dependencies:
            if service != prior:
                graph.add(service, prior)
        try:
            graph.prepare()
        except CycleError:
            raise ValueError("Service prerequisites must not form a cycle") from None
        if len({item.price_id for item in self.packs}) != len(self.packs):
            raise ValueError("Use a separate Stripe price for each package")
        if len({(item.scope, item.target_id) for item in self.overrides}) != len(self.overrides):
            raise ValueError("Use one override per location, staff member or service")
        if len({pool.name.casefold() for pool in self.resources}) != len(self.resources):
            raise ValueError("Each shared resource needs a unique name")
        if any(len(set(pool.services)) != len(pool.services) for pool in self.resources):
            raise ValueError("Select a service once per resource")
        return self

    @property
    def seat_limit(self) -> int:
        return next((item.class_capacity for item in self.overrides if item.class_capacity), 1)

    @property
    def class_times(self) -> set[tuple[int, str]]:
        return {(item.weekday, item.starts) for rule in self.overrides for item in rule.class_times}

    @property
    def allows_rescheduling(self) -> bool:
        return self.rescheduling_enabled or any(
            rule.rescheduling_enabled for rule in self.overrides
        )

    def for_booking(
        self, location: UUID | None, provider: UUID, service: UUID | None
    ) -> "SchedulingSettings":
        targets = {"location": location, "provider": provider, "service": service}
        matches = {
            item.scope: item for item in self.overrides if targets[item.scope] == item.target_id
        }
        effective = self.model_copy()
        for scope in targets:
            if rule := matches.get(scope):
                if rule.rescheduling_enabled is not None:
                    effective.rescheduling_enabled = rule.rescheduling_enabled
                if rule.cancellation_notice_minutes is not None:
                    effective.cancellation_notice_minutes = rule.cancellation_notice_minutes
                if rule.start_interval_minutes is not None:
                    effective.start_interval_minutes = rule.start_interval_minutes
                if rule.minimum_notice_minutes is not None:
                    effective.minimum_notice_minutes = rule.minimum_notice_minutes
                if rule.booking_horizon_days is not None:
                    effective.booking_horizon_days = rule.booking_horizon_days
        effective.overrides = list(matches[scope] for scope in targets if scope in matches)
        return effective


def _by_language(values: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for code, text in values.items():
        if not known(code):
            raise ValueError(f"Unknown language: {code}")
        if len(text) > 1000:
            raise ValueError("Keep each text under 1000 characters")
        if text.strip():
            cleaned[normalize(code)] = text.strip()
    return cleaned


MessageKind = Literal["confirmation_text", "reminder_text", "cancellation_text"]


class NotificationSettings(Section):
    recipients: list[str] = Field(default_factory=list[str], max_length=20)
    confirmations_enabled: bool = True
    reminders_enabled: bool = True
    reminder_hours_before: int = Field(default=24, ge=1, le=168)
    # After a visit is marked seen: "how was it? reply 1 to 5". A 4 or 5 is sent the
    # review link when there is one; a 1 to 3 opens a ticket for the team.
    feedback_enabled: bool = False
    feedback_hours_after: int = Field(default=2, ge=1, le=48)
    review_link: str = Field(default="", max_length=500, pattern=r"^(https://\S+)?$")
    # Someone rang and hung up before saying anything: text them that the clinic missed
    # them and that they can reply there. (The team always gets a call-back ticket.)
    missed_call_text_enabled: bool = False
    confirmation_text: str = Field(min_length=1, max_length=1000)
    reminder_text: str = Field(min_length=1, max_length=1000)
    cancellation_text: str = Field(
        default="Hi {{patient_name}}, your appointment at {{clinic_name}} on {{starts_at}} "
        "has been cancelled.",
        min_length=1,
        max_length=1000,
    )

    @field_validator("recipients")
    @classmethod
    def valid_recipients(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) for value in values):
            raise ValueError("Use valid email addresses")
        if len({value.lower() for value in values}) != len(values):
            raise ValueError("Each address can be listed once")
        return values

    # Send texts through this Twilio Messaging Service (MG...) instead of from the
    # clinic's number: needed for an Indian DLT-registered sender ID or a short code.
    messaging_service_sid: str = Field(default="", pattern=r"^(MG[0-9a-fA-F]{32})?$")
    # The three texts in the clinic's other languages: language -> kind -> text. The
    # texts above are in its main language; a language without its own here uses the
    # product's wording for it.
    translations: dict[str, dict[MessageKind, str]] = Field(
        default_factory=dict[str, dict[MessageKind, str]], max_length=8
    )

    @field_validator("confirmation_text", "reminder_text", "cancellation_text")
    @classmethod
    def valid_variables(cls, value: str) -> str:
        if not set(re.findall(r"\{\{\s*([^}]+?)\s*\}\}", value)) <= TEMPLATE_VARIABLES:
            raise ValueError("Use only: " + ", ".join(sorted(TEMPLATE_VARIABLES)))
        return value

    @field_validator("translations")
    @classmethod
    def valid_translations(
        cls, values: dict[str, dict[MessageKind, str]]
    ) -> dict[str, dict[MessageKind, str]]:
        cleaned: dict[str, dict[MessageKind, str]] = {}
        for code, texts in values.items():
            if not known(code):
                raise ValueError(f"Unknown language: {code}")
            kept: dict[MessageKind, str] = {
                kind: cls.valid_variables(text.strip())
                for kind, text in texts.items()
                if text.strip()
            }
            if any(len(text) > 1000 for text in kept.values()):
                raise ValueError("Keep each text under 1000 characters")
            if kept:
                cleaned[normalize(code)] = kept
        return cleaned

    def text(self, kind: MessageKind, language: str, main_language: str) -> str:
        """The clinic's wording of a message in a language: its own, its main-language
        text when that is the language, or the product's wording for that language."""
        code = normalize(language)
        own = self.translations.get(code, {}).get(kind)
        if own:
            return own
        if code == normalize(main_language):
            return getattr(self, kind)
        return pack(code).clinic_texts[kind]


class PrivacySettings(Section):
    # Call transcripts older than this are deleted by the worker. Calls are not recorded.
    transcript_retention_days: int = Field(default=90, ge=1, le=365)
    caller_verification: VerificationPolicy = Field(default_factory=VerificationPolicy)
    # On a call, the number shown can be faked. Off: a matching number is enough to
    # book, but seeing, moving or cancelling an appointment needs a code from reception
    # or goes to staff. By text message a matching number is always enough: the reply
    # only ever reaches that phone.
    known_number_can_manage: bool = False
    # On: a caller can still see, move and cancel their own appointments by giving the
    # name on the appointment (and its number, when they call from another phone), the
    # way they would at the desk. Off: that needs a code from reception or goes to staff.
    confirm_callers_by_name: bool = True
    # On: once a caller is verified, the receptionist is reminded of their last calls and
    # coming appointments, so they are not asked everything again.
    remember_callers: bool = True
    # Off: an event in a provider's own calendar says only what kind of visit it is.
    calendar_shows_patient_name: bool = False


class TicketSettings(Section):
    categories: list[str] = Field(min_length=1, max_length=30)

    @field_validator("categories")
    @classmethod
    def valid_categories(cls, values: list[str]) -> list[str]:
        if any(not 1 <= len(value) <= 60 for value in values):
            raise ValueError("A category name has 1 to 60 characters")
        if len({value.lower() for value in values}) != len(values):
            raise ValueError("Each category can be listed once")
        return values


class ClinicConfiguration(Section):
    """Everything in `tenant_settings.document`."""

    business_type: BusinessType = BusinessType.CLINIC
    clinic: ClinicSettings
    hours: HoursSettings
    receptionist: ReceptionistSettings
    calls: CallSettings
    scheduling: SchedulingSettings
    notifications: NotificationSettings
    privacy: PrivacySettings
    tickets: TicketSettings

    @property
    def waitlist_enabled(self) -> bool:
        enabled = self.scheduling.waitlist_enabled
        return enabled if enabled is not None else self.business_type not in SALON_TEMPLATES

    def transfer_targets_now(self, instant: datetime) -> list[TransferTarget]:
        """Where a caller can be put through at this moment, the default first."""
        is_open = self.is_open(instant)
        if not is_open and self.hours.after_hours != "transfer":
            return []
        return [
            target
            for target in self.calls.transfer_targets
            if target.when == "always" or (target.when == "open") == is_open
        ]

    def is_open(self, instant: datetime) -> bool:
        if instant.tzinfo is None:
            raise ValueError("Use an aware instant")
        local = instant.astimezone(ZoneInfo(self.clinic.timezone))
        if local.date() in self.hours.holidays:
            return False
        return any(
            window.weekday == local.weekday() and window.opens <= local.time() < window.closes
            for window in self.hours.windows
        )


class SettingsSection(StrEnum):
    CLINIC = "clinic"
    HOURS = "hours"
    RECEPTIONIST = "receptionist"
    CALLS = "calls"
    SCHEDULING = "scheduling"
    NOTIFICATIONS = "notifications"
    PRIVACY = "privacy"
    TICKETS = "tickets"


SECTION_MODELS: dict[SettingsSection, type[Section]] = {
    SettingsSection.CLINIC: ClinicSettings,
    SettingsSection.HOURS: HoursSettings,
    SettingsSection.RECEPTIONIST: ReceptionistSettings,
    SettingsSection.CALLS: CallSettings,
    SettingsSection.SCHEDULING: SchedulingSettings,
    SettingsSection.NOTIFICATIONS: NotificationSettings,
    SettingsSection.PRIVACY: PrivacySettings,
    SettingsSection.TICKETS: TicketSettings,
}


class SettingsView(Section):
    version: int
    updated_at: datetime
    settings: ClinicConfiguration


class FieldChange(Section):
    field: str
    before: JsonValue
    after: JsonValue


class SettingsChangeView(Section):
    id: UUID
    section: SettingsSection
    version: int
    changed_by: str
    created_at: datetime
    changes: list[FieldChange]


class SettingsChangePage(Section):
    items: list[SettingsChangeView]
    next_cursor: str | None
