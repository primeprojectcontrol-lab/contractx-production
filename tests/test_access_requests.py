from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

file = Path(__file__).parents[1] / "app/routers/access_requests_router.py"
spec = importlib.util.spec_from_file_location("eoi_router", file)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

app = FastAPI()
app.include_router(module.router)
client = TestClient(app)
ID = str(uuid4())
REAL_ASYNC_CLIENT = httpx.AsyncClient
DATA = dict(
    full_name="Alice Test",
    work_email="Alice@example.org",
    company_name="Example Construction",
    industry_role="Main Contractor",
    country="India",
    requested_plan="DEMO",
    estimated_projects=1,
)


def mock_transport(
    monkeypatch,
    db_status=201,
    provider_status=200,
    resend_id=True,
    config=True,
    internal_provider_status=200,
    internal_resend_id=True,
):
    events = []

    def handler(request: httpx.Request):
        kind = request.url.path
        body = json.loads(request.content) if request.content else None
        events.append((request, body))
        if kind == "/rest/v1/access_requests" and request.method == "POST":
            return httpx.Response(
                db_status,
                json=[{"id": ID, "status": "INTEREST_REGISTERED"}]
                if db_status == 201 else {"message": "error"},
            )
        if kind == "/rest/v1/access_requests" and request.method == "PATCH":
            return httpx.Response(200, json=[{"id": ID}])
        if kind == "/emails":
            is_internal = request.headers.get("Idempotency-Key", "").endswith("-internal-v1")
            status = internal_provider_status if is_internal else provider_status
            include_id = internal_resend_id if is_internal else resend_id
            return httpx.Response(status, json={"id": "email-provider-id"} if include_id else {})
        raise AssertionError(f"Unexpected URL {request.url}")

    def factory(*args, **kwargs):
        return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)
    monkeypatch.setenv("SUPABASE_URL", "https://fake.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "fake-test-secret")
    monkeypatch.setenv("CONTRACTX_INTERNAL_NOTIFICATION_TO", "info@contractx.co")
    monkeypatch.delenv("CONTRACTX_EMAIL_FROM", raising=False)
    if config:
        monkeypatch.setenv("RESEND_API_KEY", "re_fake_key")
    else:
        monkeypatch.delenv("RESEND_API_KEY", raising=False)
    return events


def test_demo_success_persist_first_then_send(monkeypatch):
    events = mock_transport(monkeypatch)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 201
    assert result.json()["request_id"] == ID
    assert [r.method for r, _ in events] == ["POST", "PATCH", "POST", "PATCH", "POST"]
    assert events[0][1]["email_status"] == "PENDING"
    assert events[2][0].headers["Idempotency-Key"] == f"contractx-eoi-{ID}-ack-v1"
    assert events[2][1]["from"] == "ContractX <noreply@contractx.co>"
    assert events[2][1]["to"] == ["alice@example.org"]
    assert events[2][1]["reply_to"] == "info@contractx.co"
    assert "does not activate demo access" in events[2][1]["text"]
    assert events[3][1]["email_status"] == "ACCEPTED"

    internal_request, internal_body = events[4]
    assert internal_request.url.path == "/emails"
    assert internal_request.headers["Idempotency-Key"] == f"contractx-eoi-{ID}-internal-v1"
    assert internal_body["to"] == ["info@contractx.co"]
    assert internal_body["reply_to"] == "info@contractx.co"
    assert internal_body["subject"] == "ContractX | New DEMO Registration"
    assert "Alice Test" in internal_body["text"]
    assert "alice@example.org" in internal_body["text"]
    assert ID in internal_body["text"]


def test_each_plan_has_distinct_subject_and_internal_notification(monkeypatch):
    for plan, phrase in [("BUSINESS", "Single Project"), ("ENTERPRISE", "Enterprise")]:
        events = mock_transport(monkeypatch)
        response = client.post("/api/v1/access-requests", json={**DATA, "requested_plan": plan})
        assert response.status_code == 201
        assert phrase in events[2][1]["subject"]
        assert events[4][1]["subject"] == f"ContractX | New {plan} Registration"
        assert events[4][1]["to"] == ["info@contractx.co"]


def test_provider_failure_does_not_erase_registration(monkeypatch):
    events = mock_transport(monkeypatch, provider_status=422)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 201
    assert events[3][1]["email_status"] == "FAILED"
    assert events[4][1]["to"] == ["info@contractx.co"]


def test_internal_provider_failure_does_not_erase_registration(monkeypatch):
    events = mock_transport(monkeypatch, internal_provider_status=403)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 201
    assert events[3][1]["email_status"] == "ACCEPTED"
    assert events[4][1]["to"] == ["info@contractx.co"]


def test_internal_missing_provider_id_does_not_erase_registration(monkeypatch):
    events = mock_transport(monkeypatch, internal_resend_id=False)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 201
    assert events[3][1]["email_status"] == "ACCEPTED"
    assert len(events) == 5


def test_no_email_key_marks_failure(monkeypatch):
    events = mock_transport(monkeypatch, config=False)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 201
    assert not any(str(r.url).startswith("https://api.resend.com") for r, _ in events)
    assert events[-1][1]["email_status"] == "FAILED"


def test_database_error_never_sends_email(monkeypatch):
    events = mock_transport(monkeypatch, db_status=403)
    result = client.post("/api/v1/access-requests", json=DATA)
    assert result.status_code == 502
    assert len(events) == 1


def test_untrusted_origin_is_rejected(monkeypatch):
    events = mock_transport(monkeypatch)
    result = client.post("/api/v1/access-requests", json=DATA, headers={"Origin": "https://evil.example"})
    assert result.status_code == 403 and len(events) == 0


def test_html_escaped(monkeypatch):
    events = mock_transport(monkeypatch)
    result = client.post("/api/v1/access-requests", json={**DATA, "full_name": "<script> Other"})
    assert result.status_code == 201
    html = events[2][1]["html"]
    assert "&lt;script&gt;" in html and "Hello <script>" not in html
    internal_html = events[4][1]["html"]
    assert "&lt;script&gt;" in internal_html
    assert "<script>" not in internal_html
