"""Twilio REST helpers for outbound judge/test calls, SMS alert dispatch, and webhook signature checks."""

from __future__ import annotations

import os
from typing import Any, Dict, Optional


def twilio_configured() -> bool:
    return bool(
        os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        and os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
        and os.environ.get("TWILIO_PHONE_NUMBER", "").strip()
    )


def get_public_phone_number() -> Optional[str]:
    num = os.environ.get("TWILIO_PHONE_NUMBER", "").strip()
    return num or None


def send_sms_alert(to_number: str, message_body: str) -> Dict[str, Any]:
    """Send a real SMS via Twilio REST API when configured, or report unconfigured honestly."""
    to_clean = (to_number or "").strip()
    if not to_clean.startswith("+"):
        return {
            "sent": False,
            "mode": "invalid_number",
            "detail": "Phone number must be in E.164 format (e.g. +14155551234 or +2348066942864).",
        }

    if not twilio_configured():
        return {
            "sent": False,
            "mode": "twilio_not_configured",
            "to": to_clean,
            "preview": message_body[:240],
            "detail": "Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_PHONE_NUMBER to dispatch live SMS.",
        }

    from twilio.rest import Client

    client = Client(
        os.environ["TWILIO_ACCOUNT_SID"].strip(),
        os.environ["TWILIO_AUTH_TOKEN"].strip(),
    )
    msg = client.messages.create(
        body=message_body[:320],
        from_=os.environ["TWILIO_PHONE_NUMBER"].strip(),
        to=to_clean,
    )
    return {
        "sent": True,
        "mode": "twilio_live",
        "message_sid": msg.sid,
        "status": msg.status,
        "to": to_clean,
    }


def place_outbound_call(to_number: str, twiml_url: str) -> Dict[str, Any]:
    """Initiate an outbound Twilio Voice call that connects straight into ConversationRelay."""
    to_clean = (to_number or "").strip()
    if not to_clean.startswith("+") or len(to_clean) < 8:
        raise ValueError("Phone number must be in E.164 format (for example +14155551234).")
    if not twilio_configured():
        raise RuntimeError(
            "Twilio credentials are not configured yet (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER)."
        )

    from twilio.rest import Client

    client = Client(
        os.environ["TWILIO_ACCOUNT_SID"].strip(),
        os.environ["TWILIO_AUTH_TOKEN"].strip(),
    )
    call = client.calls.create(
        to=to_clean,
        from_=os.environ["TWILIO_PHONE_NUMBER"].strip(),
        url=twiml_url,
        method="POST",
    )
    return {
        "call_sid": call.sid,
        "status": call.status,
        "to": to_clean,
        "from": os.environ["TWILIO_PHONE_NUMBER"].strip(),
    }


def validate_twilio_signature(url: str, params: Dict[str, Any], signature: str) -> bool:
    """Verify X-Twilio-Signature on incoming webhooks when VALIDATE_TWILIO_SIGNATURE=true."""
    if os.environ.get("VALIDATE_TWILIO_SIGNATURE", "false").lower() != "true":
        return True
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not token or not signature:
        return False
    from twilio.request_validator import RequestValidator

    return RequestValidator(token).validate(url, params, signature)
