from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.prompts import prompt_parts
from app.ai.session import Channel, Session
from app.conversation.manager import ConversationStateManager
from app.conversation.state import SafetyDecision
from app.platform.defaults import product_defaults
from app.safety.engine import SafetyEngine
from app.safety.numbers import emergency_lines
from app.settings.defaults import default_settings
from app.settings.industries import INDUSTRIES, SALON_TEMPLATES, BusinessType
from app.settings.schemas import BookingOverride, ClinicConfiguration, SettingsSection


def test_legacy_configuration_and_immutable_industry() -> None:
    old = default_settings("Practice").model_dump(exclude={"business_type"})
    assert ClinicConfiguration.model_validate(old).business_type == BusinessType.CLINIC
    with pytest.raises(ValidationError):
        ClinicConfiguration.model_validate({**old, "business_type": "salon"})
    assert "business_type" not in {item.value for item in SettingsSection}
    assert set(INDUSTRIES) == set(BusinessType)


@pytest.mark.parametrize("booking", [False, True])
@pytest.mark.parametrize("industry", list(BusinessType))
def test_policy_composes_industry_with_actual_booking_capability(
    industry: BusinessType, booking: bool
) -> None:
    defaults = product_defaults(industry)
    config = defaults.settings_for("Example", "Europe/London", industry)
    config.receptionist.can_book = booking
    config.receptionist.instructions = "Use our published price list."
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    session = Session(state.tenant_id, state.call_id, "test", uuid4(), config, frozenset())
    policy, _ = prompt_parts(session, state)
    assert ("Booking a new appointment" in policy) == booking
    assert ("Never infer credentials" in policy) == (industry == BusinessType.MED_SPA)
    assert "Use our published price list." in policy
    assert "Never guess" in policy
    if industry == BusinessType.MED_SPA:
        assert "adverse reactions" in policy and "assess eligibility" in policy
        assert [s.name for s in defaults.services] == ["Consultation"]
        assert not config.hours.windows
        assert "Doctor Rao, our GP" not in policy
    elif industry == BusinessType.CLINIC:
        assert defaults.services[0].name == "New patient visit"
    else:
        assert INDUSTRIES[industry].display_name in policy
        assert "Never give a diagnosis" in policy
        assert "Doctor Rao, our GP" not in policy
        assert not config.hours.windows
        assert not config.scheduling.ask_date_of_birth
        assert [service.name for service in defaults.services] == [
            name for _, name, _ in SALON_TEMPLATES[industry].services
        ]
        assert (
            SALON_TEMPLATES[industry].booking_questions in INDUSTRIES[industry].knowledge_template
        )


@pytest.mark.parametrize(
    ("timezone", "number"), [("Europe/London", "9 9 9"), ("America/New_York", "9 1 1")]
)
async def test_emergency_after_treatment_blocks_booking(timezone: str, number: str) -> None:
    settings = product_defaults(BusinessType.MED_SPA).settings_for(
        "Practice", timezone, BusinessType.MED_SPA
    )
    state = ConversationStateManager.create_initial_state(uuid4(), uuid4(), "CA" + "0" * 32)
    engine = SafetyEngine()
    engine.lines = emergency_lines(settings.clinic.phone, settings.clinic.timezone)
    reply = await engine.evaluate(state, "I can't breathe after my treatment")
    assert state.safety_state.decision == SafetyDecision.EMERGENCY_PROTOCOL
    assert reply and number in reply


@pytest.mark.parametrize("channel", ["voice", "sms", "test"])
@pytest.mark.parametrize("industry", list(BusinessType))
@pytest.mark.parametrize("enabled", [True, False])
def test_workspace_controls_never_grant_a_disabled_capability(
    channel: Channel, industry: BusinessType, enabled: bool
) -> None:
    config = product_defaults(industry).settings_for("Example", "Asia/Kolkata", industry)
    assert config.waitlist_enabled == (industry not in SALON_TEMPLATES)
    config.receptionist.can_book = True
    config.scheduling.waitlist_enabled = enabled
    config.scheduling.rescheduling_enabled = not enabled

    def tools() -> frozenset[str]:
        session = Session(
            uuid4(), uuid4(), channel, uuid4(), config, config.receptionist.allowed_tools
        )
        return session.available_tools

    assert ("join_waitlist" in tools()) == enabled
    assert ("reschedule_appointment" in tools()) != enabled
    config.receptionist.can_book = False
    assert not tools().intersection({"join_waitlist", "book_appointment", "reschedule_appointment"})


def test_override_precedence_and_more_restrictive_access_do_not_leak() -> None:
    location, provider, service = uuid4(), uuid4(), uuid4()
    rules = default_settings("Example").scheduling
    rules.overrides = [
        BookingOverride(scope="service", target_id=service, minimum_notice_minutes=25),
        BookingOverride(
            scope="location", target_id=location, minimum_notice_minutes=15, staff_only=True
        ),
        BookingOverride(
            scope="provider", target_id=provider, minimum_notice_minutes=20, booking_horizon_days=8
        ),
    ]
    selected = rules.for_booking(location, provider, service)
    assert (selected.minimum_notice_minutes, selected.booking_horizon_days) == (25, 8)
    assert any(rule.staff_only for rule in selected.overrides)
    elsewhere = rules.for_booking(uuid4(), provider, None)
    assert elsewhere.minimum_notice_minutes == 20
    assert not any(rule.staff_only for rule in elsewhere.overrides)
    assert rules.minimum_notice_minutes == 60 and rules.booking_horizon_days == 60
