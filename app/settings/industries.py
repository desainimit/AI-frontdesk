from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel


class BusinessType(StrEnum):
    CLINIC = "clinic"
    MED_SPA = "med_spa"
    HAIR_SALON = "hair_salon"
    BEAUTY_SALON = "beauty_salon"
    NAIL_SALON = "nail_salon"
    MASSAGE_SPA = "massage_spa"
    WELLNESS_CENTER = "wellness_center"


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


@dataclass(frozen=True)
class SalonTemplate:
    services: tuple[tuple[str, str, int], ...]  # Category, service name, sample minutes.
    booking_questions: str
    follow_up: str


SALON_TEMPLATES = {
    BusinessType.HAIR_SALON: SalonTemplate(
        (
            ("Cuts", "Haircut", 45),
            ("Color", "Hair coloring", 120),
            ("Color", "Highlights", 150),
            ("Treatments", "Hair treatment", 45),
            ("Styling", "Blowout", 45),
            ("Styling", "Bridal or event styling", 90),
        ),
        "For color, highlights or styling, ask about length, color history, desired result "
        "or event timing only when that affects the configured service or slot. Offer a "
        "consultation or team callback if the correct service or time is uncertain.",
        "Hi {{patient_name}}, would you like help planning your next visit to {{clinic_name}}?",
    ),
    BusinessType.BEAUTY_SALON: SalonTemplate(
        (
            ("Skin care", "Facial", 60),
            ("Skin care", "Skin treatment consultation", 30),
            ("Makeup", "Makeup appointment", 60),
            ("Brows", "Brow shaping", 30),
            ("Lashes", "Lash extensions", 90),
            ("Packages", "Event makeup package consultation", 30),
        ),
        "Clarify which service or package they want and ask about event timing or existing "
        "lash extensions only when needed. Refer questions about skin conditions or "
        "treatment suitability to the team.",
        "Hi {{patient_name}}, how was your visit to {{clinic_name}}? Reply if we can help.",
    ),
    BusinessType.NAIL_SALON: SalonTemplate(
        (
            ("Manicures", "Manicure", 30),
            ("Pedicures", "Pedicure", 45),
            ("Gel", "Gel manicure", 45),
            ("Extensions", "Acrylic or nail extensions", 90),
            ("Maintenance", "Removal and gel manicure", 75),
            ("Nail art", "Manicure with nail art", 60),
        ),
        "Ask about existing gel or acrylic, removal, extensions or design complexity only "
        "when it changes the service. Use a configured longer service for art or removal "
        "with another treatment. If no matching service exists, ask staff to confirm timing.",
        "Hi {{patient_name}}, reply if you'd like help arranging nail maintenance "
        "with {{clinic_name}}.",
    ),
    BusinessType.MASSAGE_SPA: SalonTemplate(
        (
            ("Massage", "Relaxation massage (30 minutes)", 30),
            ("Massage", "Relaxation massage (60 minutes)", 60),
            ("Massage", "Deep tissue massage (60 minutes)", 60),
            ("Spa treatments", "Body treatment", 60),
        ),
        "Confirm the massage type and duration only if unclear, and respect therapist "
        "preferences. Repeat only published preparation. Take a message for a coordinated "
        "couples booking or a question about pain or treatment suitability.",
        "Hi {{patient_name}}, thanks for visiting {{clinic_name}}. Reply if you'd like "
        "help with a future visit.",
    ),
    BusinessType.WELLNESS_CENTER: SalonTemplate(
        (
            ("Yoga", "Private yoga session", 60),
            ("Meditation", "Guided meditation session", 30),
            ("Consultations", "Personal wellness consultation", 45),
            ("Wellness", "Individual wellness session", 60),
        ),
        "Clarify whether they want a private session or a class only when unclear. Book "
        "configured private visits or one available class seat. For a party or series, "
        "take a message. Use the waiting list only when enabled and do not guess capacity.",
        "Hi {{patient_name}}, would you like help finding another session at {{clinic_name}}?",
    ),
}

for _type, _name, _staff in (
    (BusinessType.HAIR_SALON, "Hair Salon", "Stylist"),
    (BusinessType.BEAUTY_SALON, "Beauty Salon", "Specialist"),
    (BusinessType.NAIL_SALON, "Nail Salon", "Nail technician"),
    (BusinessType.MASSAGE_SPA, "Massage & Spa", "Therapist"),
    (BusinessType.WELLNESS_CENTER, "Wellness Center", "Instructor"),
):
    _template = SALON_TEMPLATES[_type]
    INDUSTRIES[_type] = Industry(
        business_type=_type,
        display_name=_name,
        person="Client",
        provider=_staff,
        booking="Appointment",
        setup=(
            "Review the suggested services, prices and durations. Add staff and actual "
            "working hours. Publish your booking policies and preparation instructions "
            "before activating the receptionist."
        ),
        knowledge_template=(
            f"# {_name} FAQs\n\n"
            "## What services, add-ons or packages do we offer?\n\n"
            "Add only confirmed services, inclusions, prices and currencies here.\n\n"
            "## What should we ask before booking?\n\n"
            f"{_template.booking_questions}\n\n"
            "## Which staff offer each service, and what should clients do before arriving?\n\n"
            "## What are our cancellation, rescheduling, deposit and late-arrival policies?\n\n"
            "## When should we take a message, and how do staff follow up?\n\n"
            f"Suggested follow-up for staff to edit: {_template.follow_up}\n"
        ),
    )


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
