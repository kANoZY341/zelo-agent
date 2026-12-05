"""Signed WhatsApp outbound-status claims without delivery authority."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.whatsapp_signature import verify_whatsapp_webhook_signature
from app.whatsapp_text_events import (
    _ACCOUNT_ID,
    _MESSAGE_ID,
    _SENDER_ID,
    _object,
    _only_item,
    _provider_id,
    _reject_duplicate_keys,
    _reject_json_constant,
    _utc_claim,
)

WhatsAppStatus = Literal["sent", "delivered", "read", "failed"]
_USER_ID = re.compile(r"US\.[0-9]{1,32}\Z", re.ASCII)


def _user_id(value: Any) -> str:
    if type(value) is not str or _USER_ID.fullmatch(value) is None:
        raise ValueError("whatsapp_status_payload_unsupported")
    return value


@dataclass(frozen=True, repr=False)
class UntrustedWhatsAppDeliveryStatus:
    """A signed provider claim that still needs account and attempt binding."""

    waba_id: str
    phone_number_id: str
    recipient_wa_id: str
    outgoing_message_id: str
    status: WhatsAppStatus
    provider_timestamp: datetime
    provider_account_approved: bool = False
    outgoing_attempt_bound: bool = False
    delivery_confirmed: bool = False
    mind_admission_authority: bool = False


def _extract(root: dict[str, Any]) -> UntrustedWhatsAppDeliveryStatus | None:
    if root.get("object") != "whatsapp_business_account":
        raise ValueError("whatsapp_status_payload_unsupported")
    entry = _object(_only_item(root.get("entry")))
    waba_id = _provider_id(entry.get("id"), _ACCOUNT_ID)
    change = _object(_only_item(entry.get("changes")))
    if change.get("field") != "messages":
        raise ValueError("whatsapp_status_payload_unsupported")
    value = _object(change.get("value"))
    if value.get("messaging_product") != "whatsapp":
        raise ValueError("whatsapp_status_payload_unsupported")
    metadata = _object(value.get("metadata"))
    phone_number_id = _provider_id(metadata.get("phone_number_id"), _ACCOUNT_ID)
    statuses = value.get("statuses")
    messages = value.get("messages")
    if "statuses" not in value:
        if messages is not None and value.get("errors") is None:
            _only_item(messages)
            return None
        raise ValueError("whatsapp_status_payload_unsupported")
    if messages is not None or value.get("errors") is not None:
        raise ValueError("whatsapp_status_payload_unsupported")
    status = _object(_only_item(statuses))
    required = {"id", "status", "timestamp", "recipient_id"}
    allowed = required | {
        "conversation",
        "pricing",
        "errors",
        "recipient_user_id",
        "biz_opaque_callback_data",
    }
    if not required <= status.keys() or not status.keys() <= allowed:
        raise ValueError("whatsapp_status_payload_unsupported")
    outgoing_message_id = _provider_id(status.get("id"), _MESSAGE_ID)
    recipient_wa_id = _provider_id(status.get("recipient_id"), _SENDER_ID)
    recipient_user_id = (
        _user_id(status["recipient_user_id"]) if "recipient_user_id" in status else None
    )
    contacts = value.get("contacts")
    if contacts is not None:
        contact = _object(_only_item(contacts))
        if _provider_id(contact.get("wa_id"), _SENDER_ID) != recipient_wa_id:
            raise ValueError("whatsapp_status_payload_unsupported")
        if "user_id" in contact:
            contact_user_id = _user_id(contact["user_id"])
            if recipient_user_id is not None and contact_user_id != recipient_user_id:
                raise ValueError("whatsapp_status_payload_unsupported")
    state = status.get("status")
    if type(state) is not str or state not in ("sent", "delivered", "read", "failed"):
        raise ValueError("whatsapp_status_payload_unsupported")
    provider_timestamp = _utc_claim(status.get("timestamp"))
    errors = status.get("errors")
    if state == "failed":
        if "conversation" in status or "pricing" in status:
            raise ValueError("whatsapp_status_payload_unsupported")
        if (
            type(errors) is not list
            or not 1 <= len(errors) <= 4
            or any(
                type(x) is not dict
                or type(x.get("code")) is not int
                or not 1 <= x["code"] <= 1_000_000
                for x in errors
            )
        ):
            raise ValueError("whatsapp_status_payload_unsupported")
    elif errors is not None:
        raise ValueError("whatsapp_status_payload_unsupported")
    for optional in ("conversation", "pricing"):
        if optional in status and type(status[optional]) is not dict:
            raise ValueError("whatsapp_status_payload_unsupported")
    for optional in ("biz_opaque_callback_data",):
        if optional in status and (
            type(status[optional]) is not str
            or not 1 <= len(status[optional]) <= 512
            or "\x00" in status[optional]
        ):
            raise ValueError("whatsapp_status_payload_unsupported")
    return UntrustedWhatsAppDeliveryStatus(
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        recipient_wa_id=recipient_wa_id,
        outgoing_message_id=outgoing_message_id,
        status=state,
        provider_timestamp=provider_timestamp,
    )


def extract_signed_whatsapp_delivery_status(
    raw_body: bytes, signature_header: str, *, app_secret: bytes
) -> UntrustedWhatsAppDeliveryStatus | None:
    """Extract one bounded status after HMAC verification, without promoting it.

    A live adapter must authenticate the account registry, bind an outgoing
    attempt and enforce status ordering before asserting delivery state.
    """

    if not verify_whatsapp_webhook_signature(raw_body, signature_header, app_secret=app_secret):
        raise ValueError("whatsapp_status_signature_invalid")
    try:
        root = json.loads(
            raw_body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ValueError("whatsapp_status_payload_invalid") from None
    try:
        return _extract(_object(root))
    except ValueError:
        raise ValueError("whatsapp_status_payload_unsupported") from None
