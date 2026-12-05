"""ContractX public EOI registrations + Resend acknowledgements.

Register once in FastAPI main.py:
    from app.routers.access_requests_router import router as access_requests_router
    app.include_router(access_requests_router)

Apply sql/20261202_eoi_email_tracking.sql before deploying.
"""
from __future__ import annotations

import html
from datetime import datetime, timezone
import logging
import os
import re
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/access-requests", tags=["Public Access Requests"])

class AccessRequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    full_name: str = Field(min_length=2, max_length=150)
    work_email: str = Field(min_length=5, max_length=254)
    company_name: str = Field(min_length=2, max_length=200)
    industry_role: str = Field(min_length=2, max_length=120)
    country: str = Field(min_length=2, max_length=100)
    requested_plan: Literal["DEMO", "BUSINESS", "ENTERPRISE"]
    estimated_projects: int = Field(default=1, ge=1, le=100000)

    @field_validator("work_email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.lower().strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Enter a valid email address")
        return value

class AccessRequestCreated(BaseModel):
    success: Literal[True] = True
    request_id: str
    status: str = "INTEREST_REGISTERED"
    message: str = "Your request has been received."
    # Deliberately no public email_status; an accepted registration remains valid even if email fails.

def _db_configuration() -> tuple[str, dict[str, str]]:
    url = os.getenv("SUPABASE_URL", "").rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        raise HTTPException(503, "Registration is temporarily unavailable")
    return url, {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _subject_and_body(payload: AccessRequestPayload) -> tuple[str, str, str]:
    subjects = {
        "DEMO": "ContractX | Your 1-Day Demo Request",
        "BUSINESS": "ContractX | Your Single Project Interest Registration",
        "ENTERPRISE": "ContractX | Your Enterprise Enquiry",
    }
    messages = {
        "DEMO": "Thank you for requesting a 1-Day Demo of ContractX. Your request is registered. Our team will review it and contact you about the next steps. This message does not activate demo access.",
        "BUSINESS": "Thank you for registering your interest in the ContractX Single Project solution. Our team will review your request and contact you about availability and next steps.",
        "ENTERPRISE": "Thank you for your interest in ContractX Enterprise. Our team will contact you to discuss your organisational requirements and next steps.",
    }
    name = payload.full_name.split()[0]
    text = (f"Hello {name},\n\n{messages[payload.requested_plan]}\n\n"
            "ContractX — Review. Monitor. Resolve.\n"
            "https://www.contractx.co\n\n"
            "For enquiries: info@contractx.co\n\n"
            "This is an automated acknowledgement; please do not reply directly.")
    safe_name = html.escape(name, quote=True)
    safe_message = html.escape(messages[payload.requested_plan], quote=True)
    markup = f"""<!doctype html><html><body style="margin:0;background:#f4f5f7;color:#1a2530;font-family:Arial,sans-serif">
<div style="max-width:600px;margin:24px auto;padding:34px;background:#fff;border:1px solid #e2e5e8;border-radius:12px">
<div style="font-size:24px;font-weight:700">contract<span style="color:#bb8d3f">X</span><span style="font-size:12px">.co</span></div>
<p style="font-size:13px;color:#637381">Review. Monitor. Resolve.</p>
<h2 style="font-size:20px">Thank you for your interest</h2>
<p>Hello {safe_name},</p><p style="line-height:1.65">{safe_message}</p>
<p style="line-height:1.65">Visit <a href="https://www.contractx.co">www.contractx.co</a> for more information.</p>
<p>Regards,<br><strong>Team ContractX</strong><br><a href="mailto:info@contractx.co">info@contractx.co</a></p>
<hr style="border:0;border-top:1px solid #e2e5e8"/><p style="font-size:12px;color:#6b7280">Automated acknowledgement. Please do not reply to this email.</p>
</div></body></html>"""
    return subjects[payload.requested_plan], text, markup


async def _update_email_status(client: httpx.AsyncClient, url: str, headers: dict[str, str],
                               request_id: str, fields: dict, *, expected: str | None = None) -> bool:
    endpoint = f"{url}/rest/v1/access_requests?id=eq.{request_id}"
    if expected:
        endpoint += f"&email_status=eq.{expected}"
    response = await client.patch(endpoint, headers={**headers, "Prefer": "return=representation"}, json=fields)
    if response.status_code not in (200, 204):
        raise RuntimeError(f"Email audit update rejected: HTTP {response.status_code}")
    if expected:
        rows = response.json()
        return isinstance(rows, list) and len(rows) == 1
    return True


async def _send_acknowledgement(client: httpx.AsyncClient, url: str, headers: dict[str, str],
                                request_id: str, payload: AccessRequestPayload, *, expected: str = "PENDING") -> None:
    """Claim row, request email, and record outcome. Stable key supports safe retry.

    Logs exclude email, message content and all credentials. API accepted != delivered.
    """
    try:
        claimed = await _update_email_status(client, url, headers, request_id, {
            "email_status": "SENDING", "email_last_attempt_at": datetime.now(timezone.utc).isoformat()
        }, expected=expected)
        if not claimed:
            logger.warning("EOI acknowledgement not claimed; request_id=%s", request_id)
            return
    except Exception:
        logger.exception("EOI email claim failed request_id=%s", request_id)
        return

    api_key = os.getenv("RESEND_API_KEY", "")
    if not api_key:
        await _mark_failure(client, url, headers, request_id, "RESEND_NOT_CONFIGURED")
        return
    subject, text, markup = _subject_and_body(payload)
    email = {"from": os.getenv("CONTRACTX_EMAIL_FROM", "ContractX <noreply@contractx.co>"),
             "to": [payload.work_email], "reply_to": "info@contractx.co",
             "subject": subject, "text": text, "html": markup}
    try:
        result = await client.post("https://api.resend.com/emails", headers={
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
            "Idempotency-Key": f"contractx-eoi-{request_id}-ack-v1",
        }, json=email)
        body = result.json() if result.is_success else {}
        provider_id = body.get("id") if isinstance(body, dict) else None
        if result.status_code not in (200, 201) or not isinstance(provider_id, str) or not provider_id:
            logger.error("Resend rejected EOI acknowledgement request_id=%s status=%s", request_id, result.status_code)
            await _mark_failure(client, url, headers, request_id, f"RESEND_HTTP_{result.status_code}")
            return
        await _update_email_status(client, url, headers, request_id, {
            "email_status": "ACCEPTED", "resend_email_id": provider_id,
            "email_last_error": None, "email_accepted_at": datetime.now(timezone.utc).isoformat(),
        })
    except (httpx.RequestError, ValueError, TypeError):
        logger.exception("Resend acknowledgement transport/response failure request_id=%s", request_id)
        await _mark_failure(client, url, headers, request_id, "RESEND_TRANSPORT_ERROR")
    except Exception:
        logger.exception("Resend acknowledgement audit failure request_id=%s", request_id)
        # Leave SENDING for manual investigation instead of guessing whether a provider accepted the send.


async def _mark_failure(client: httpx.AsyncClient, url: str, headers: dict[str, str], request_id: str, code: str) -> None:
    try:
        await _update_email_status(client, url, headers, request_id, {
            "email_status": "FAILED", "email_last_error": code[:100],
        })
    except Exception:
        logger.exception("Unable to persist EOI email failure request_id=%s", request_id)


async def _notify_contractx_team(
    client: httpx.AsyncClient,
    request_id: str,
    payload: AccessRequestPayload,
) -> bool:
    """Send a separate internal EOI notification without affecting registration.

    Resend acceptance is not proof of inbox delivery. This notification has
    its own idempotency key, separate from the applicant acknowledgement.
    """
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    recipient = os.getenv(
        "CONTRACTX_INTERNAL_NOTIFICATION_TO", "info@contractx.co"
    ).strip()
    if not api_key or not recipient:
        logger.error("EOI internal notification not configured request_id=%s", request_id)
        return False

    fields = (
        ("Registration ID", request_id),
        ("Applicant Name", payload.full_name),
        ("Work Email", payload.work_email),
        ("Company", payload.company_name),
        ("Industry Role", payload.industry_role),
        ("Country", payload.country),
        ("Requested Plan", payload.requested_plan),
        ("Estimated Projects", payload.estimated_projects),
    )
    text_body = "\n".join(
        f"{label}: {value if value is not None else 'Not provided'}"
        for label, value in fields
    )
    html_rows = "".join(
        "<tr>"
        f"<th style='text-align:left;padding:8px'>{html.escape(label)}</th>"
        f"<td style='padding:8px'>{html.escape(str(value) if value is not None else 'Not provided')}</td>"
        "</tr>"
        for label, value in fields
    )
    message = {
        "from": os.getenv("CONTRACTX_EMAIL_FROM", "ContractX <noreply@contractx.co>"),
        "to": [recipient],
        "reply_to": "info@contractx.co",
        "subject": f"ContractX | New {payload.requested_plan} Registration",
        "text": text_body,
        "html": (
            "<h2>New ContractX Registration</h2>"
            "<table style='border-collapse:collapse'>" + html_rows + "</table>"
        ),
    }
    try:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": f"contractx-eoi-{request_id}-internal-v1",
            },
            json=message,
            timeout=5.0,
        )
        if response.status_code not in (200, 201):
            logger.error(
                "EOI internal notification rejected request_id=%s status=%s",
                request_id, response.status_code,
            )
            return False
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not body["id"]:
            logger.error("EOI internal notification missing provider ID request_id=%s", request_id)
            return False
        logger.info("EOI internal notification accepted request_id=%s", request_id)
        return True
    except (httpx.RequestError, ValueError, TypeError):
        logger.exception("EOI internal notification send failed request_id=%s", request_id)
        return False


@router.post("", response_model=AccessRequestCreated, status_code=status.HTTP_201_CREATED)
async def create_access_request(payload: AccessRequestPayload, request: Request) -> AccessRequestCreated:
    origin = request.headers.get("origin")
    origins = {v.strip().rstrip("/") for v in os.getenv(
        "CONTRACTX_PUBLIC_ORIGINS", "https://www.contractx.co,https://contractx.co").split(",") if v.strip()}
    if origin and origin.rstrip("/") not in origins:
        raise HTTPException(403, "Origin not permitted")
    url, headers = _db_configuration()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            insert = await client.post(f"{url}/rest/v1/access_requests?select=id,status", headers={
                **headers, "Prefer": "return=representation"
            }, json={**payload.model_dump(), "status": "INTEREST_REGISTERED", "email_status": "PENDING"})
            if insert.status_code not in (200, 201):
                logger.error("EOI insert failed status=%s", insert.status_code)
                raise HTTPException(502, "Unable to save registration")
            rows = insert.json()
            if not isinstance(rows, list) or len(rows) != 1 or not rows[0].get("id"):
                raise HTTPException(502, "Unable to verify registration")
            request_id = str(UUID(rows[0]["id"]))
            await _send_acknowledgement(client, url, headers, request_id, payload)
            # Internal notification is best-effort and must never negate a saved registration.
            try:
                await _notify_contractx_team(client, request_id, payload)
            except Exception:
                logger.exception("Unexpected EOI internal notification error request_id=%s", request_id)
            return AccessRequestCreated(request_id=request_id, status=rows[0].get("status") or "INTEREST_REGISTERED")
    except httpx.RequestError:
        logger.exception("EOI upstream transport failed")
        raise HTTPException(503, "Registration temporarily unavailable") from None
    except (ValueError, TypeError, KeyError):
        logger.exception("EOI database malformed response")
        raise HTTPException(502, "Unable to verify registration") from None
