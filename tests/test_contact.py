from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.contact import CONTACT_INBOX, router
from app.api.errors import register_error_handlers
from app.core.resources import Resources
from app.core.settings import Settings

PATH = "/api/v1/contact"
INQUIRY = {
    "kind": "inquiry",
    "name": "Visitor",
    "email": "test@example.invalid",
    "category": "Pricing",
    "message": "I have a question about pricing.",
}
DEMO = {
    "kind": "demo",
    "name": "Visitor",
    "email": "test@example.invalid",
    "phone": "+1 202 555 0136",
    "business": "Example",
    "industry": "Dental",
    "size": "2-10",
    "calls": "Under 100",
    "languages": "English",
    "calendar": "None",
    "preferred_date": "2099-11-03",
    "preferred_time": "11:15",
    "timezone": "Asia/Kolkata",
}


@pytest.fixture
def contact(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Mock]:
    app = FastAPI()
    app.include_router(router)
    register_error_handlers(app)
    app.state.settings = settings.model_copy(update={"smtp_host": "smtp.invalid"})
    app.state.rate_limits = False
    app.state.resources = Mock(spec=Resources, redis=None)
    sender = Mock()
    monkeypatch.setattr("app.api.contact.send_smtp", sender)
    return TestClient(app), sender


@pytest.mark.parametrize("form", [DEMO, INQUIRY])
def test_contact_sends_to_fixed_inbox(
    contact: tuple[TestClient, Mock], form: dict[str, str]
) -> None:
    client, sender = contact
    response = client.post(PATH, json=form)
    assert response.status_code == 200 and response.json() == {"status": "submitted"}
    sender.assert_called_once()
    payload = sender.call_args.args[1]
    assert payload["to"] == CONTACT_INBOX
    assert all(value in payload["body"] for key, value in form.items() if key != "kind")


@pytest.mark.parametrize(
    "form",
    [
        DEMO | {"timezone": "Fake/Place"},
        DEMO | {"preferred_date": "2001-02-03"},
        DEMO
        | {
            "preferred_date": "2099-03-08",
            "preferred_time": "02:30",
            "timezone": "America/New_York",
        },
        DEMO | {"phone": "abcdefg"},
        DEMO | {"email": "no"},
        INQUIRY | {"to": "other@example.invalid"},
        INQUIRY | {"message": " "},
        INQUIRY | {"message": "x" * 2001},
        INQUIRY | {"name": "one\ntwo"},
    ],
)
def test_invalid_contact(contact: tuple[TestClient, Mock], form: dict[str, str]) -> None:
    client, sender = contact
    assert client.post(PATH, json=form).status_code == 422
    sender.assert_not_called()


def test_delivery_failure_is_private(contact: tuple[TestClient, Mock]) -> None:
    client, sender = contact
    sender.side_effect = OSError("private")
    response = client.post(PATH, json=INQUIRY)
    assert response.status_code == 503 and "private" not in response.text


def test_no_unprotected_delivery(contact: tuple[TestClient, Mock]) -> None:
    client, sender = contact
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.rate_limits = True
    assert client.post(PATH, json=INQUIRY).status_code == 503
    app.state.settings = app.state.settings.model_copy(update={"smtp_host": ""})
    assert client.post(PATH, json=INQUIRY).json()["error"]["code"] == "contact_unavailable"
    sender.assert_not_called()
