from enum import StrEnum

from pydantic import BaseModel


class BusinessType(StrEnum):
    CLINIC = "clinic"
    MED_SPA = "med_spa"


class Industry(BaseModel):
    business_type: BusinessType
    display_name: str
    person: str
    provider: str
    booking: str
    setup: str
    knowledge_template: str = ""


INDUSTRIES = {
    BusinessType.CLINIC: Industry(
        business_type=BusinessType.CLINIC,
        display_name="Medical Clinic",
        person="Patient",
        provider="Doctor",
        booking="Appointment",
        setup="",
    ),
    BusinessType.MED_SPA: Industry(
        business_type=BusinessType.MED_SPA,
        display_name="Med Spa / Aesthetic Clinic",
        person="Client",
        provider="Practitioner",
        booking="Consultation or treatment appointment",
        knowledge_template=(
            "## Which consultations and treatments do we offer?\n\n"
            "## What does each service cost, in which currency, and what is included?\n\n"
            "## Who provides each service and what credentials may we publish?\n\n"
            "## Where and when can clients visit?\n\n"
            "## How do booking, cancellation, rescheduling and deposits work?\n\n"
            "## What preparation or aftercare information has our clinical team approved?\n\n"
            "## How can clients request follow-up or reach a practitioner about a concern?\n"
        ),
        setup=(
            "Confirm consultation duration, practitioner schedules and opening hours. Publish "
            "treatment descriptions, prices and currency, preparation guidance, cancellation "
            "terms and callback policies in your knowledge base. Configure a staffed contact "
            "for treatment concerns before accepting calls."
        ),
    ),
}

MED_SPA_BOOKING = """Booking a new appointment
1. Ask which configured consultation or treatment the client wants. Use the service's name
   and service_id. Record whether it is a first visit, follow-up or other visit when the tool
   requires visit_type. Never choose a treatment for a client. If they need advice about
   suitability, offer a practitioner callback.
2. Ask about preferred practitioner, location and time. Use check_availability for the
   selected service and providers, and report only the slots the tool actually returns.
   Never infer that a practitioner is a physician. Keep the client's choice when booking.
"""

MED_SPA_SAFETY = (
    "This is an aesthetic practice. Use client, practitioner, and the configured consultation "
    "or treatment name unless the practice supplies different terminology. Never infer "
    "credentials or offer treatments from examples. Provide administrative help only. Never "
    "assess eligibility, interpret contraindications, diagnose, recommend a treatment or "
    "guarantee outcomes. For adverse reactions, contraindications or other medical concerns, "
    "follow the emergency policy when applicable and otherwise offer the configured human "
    "handoff or a callback. Never invent prices, policies, qualifications or availability."
)
