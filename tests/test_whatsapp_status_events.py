"""Signed status shape does not imply account ownership or delivery proof."""

import copy
import hashlib
import hmac
import json
from datetime import UTC, datetime

import pytest

from app.whatsapp_status_events import extract_signed_whatsapp_delivery_status

SECRET = bytes(range(32))


def payload(*, status="delivered"):
    record = {
        "id": "wamid.HBgLNTQ5MTExAA==",
        "status": status,
        "timestamp": "1793880000",
        "recipient_id": "15550001111",
    }
    if status == "failed":
        record["errors"] = [{"code": 131026}]
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789012",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": "987654321"},
                            "statuses": [record],
                        },
                    }
                ],
            }
        ],
    }


def signed(value):
    raw = json.dumps(value, separators=(",", ":")).encode()
    return raw, "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()


@pytest.mark.parametrize("state", ["sent", "delivered", "read", "failed"])
def test_one_signed_status_remains_an_inert_claim(state):
    raw, signature = signed(payload(status=state))
    event = extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)
    assert event.status == state
    assert event.recipient_wa_id == "15550001111"
    assert event.outgoing_message_id == "wamid.HBgLNTQ5MTExAA=="
    assert event.provider_timestamp == datetime.fromtimestamp(1793880000, tz=UTC)
    assert not event.provider_account_approved
    assert not event.outgoing_attempt_bound
    assert not event.delivery_confirmed
    assert not event.mind_admission_authority
    assert "15550001111" not in repr(event)


def test_signed_message_only_is_not_a_status():
    value = payload()
    entry = value["entry"][0]["changes"][0]["value"]
    entry.pop("statuses")
    entry["messages"] = [{"type": "text"}]
    raw, signature = signed(value)
    assert extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET) is None


def test_documented_optional_contact_and_callback_fields_are_accepted():
    value = payload(status="sent")
    body = value["entry"][0]["changes"][0]["value"]
    body["contacts"] = [
        {"profile": {"name": "Recipient"}, "wa_id": "15550001111", "user_id": "US.111222333"}
    ]
    body["statuses"][0]["recipient_user_id"] = "US.111222333"
    body["statuses"][0]["biz_opaque_callback_data"] = "opaque-callback"
    raw, signature = signed(value)
    event = extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)
    assert event.status == "sent"
    assert "opaque-callback" not in repr(event)


def test_signature_covers_exact_bytes():
    raw, signature = signed(payload())
    with pytest.raises(ValueError, match="whatsapp_status_signature_invalid"):
        extract_signed_whatsapp_delivery_status(raw + b" ", signature, app_secret=SECRET)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda v: v["entry"].append(copy.deepcopy(v["entry"][0])),
        lambda v: v["entry"][0]["changes"][0]["value"].update({"messages": [{"type": "text"}]}),
        lambda v: v["entry"][0]["changes"][0]["value"].update(
            {"contacts": [{"wa_id": "15550002222"}]}
        ),
        lambda v: v["entry"][0]["changes"][0]["value"]["statuses"].append({"status": "read"}),
        lambda v: v["entry"][0]["changes"][0]["value"]["statuses"][0].update({"status": "unknown"}),
        lambda v: v["entry"][0]["changes"][0]["value"]["statuses"][0].update(
            {"errors": [{"code": 1}]}
        ),
        lambda v: v["entry"][0]["changes"][0]["value"]["statuses"][0].update({"timestamp": "0"}),
        lambda v: v["entry"][0]["changes"][0]["value"]["statuses"][0].update(
            {"recipient_id": "bad"}
        ),
    ],
)
def test_mixed_batched_or_contradictory_status_is_refused(mutation):
    value = payload()
    mutation(value)
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)


def test_duplicate_json_key_is_refused():
    raw, _ = signed(payload())
    altered = raw.replace(b'"status":"delivered"', b'"status":"sent","status":"delivered"')
    signature = "sha256=" + hmac.new(SECRET, altered, hashlib.sha256).hexdigest()
    with pytest.raises(ValueError, match="whatsapp_status_payload_invalid"):
        extract_signed_whatsapp_delivery_status(altered, signature, app_secret=SECRET)


def test_failed_status_requires_bounded_error_shape():
    value = payload(status="failed")
    value["entry"][0]["changes"][0]["value"]["statuses"][0].pop("errors")
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)


@pytest.mark.parametrize("errors", [[{}], [{"code": "131026"}], [{"code": True}]])
def test_failed_status_rejects_malformed_error_code(errors):
    value = payload(status="failed")
    value["entry"][0]["changes"][0]["value"]["statuses"][0]["errors"] = errors
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)


def test_conflicting_user_ids_are_refused():
    value = payload()
    body = value["entry"][0]["changes"][0]["value"]
    body["contacts"] = [{"wa_id": "15550001111", "user_id": "US.111"}]
    body["statuses"][0]["recipient_user_id"] = "US.222"
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)


@pytest.mark.parametrize("extra", ["conversation", "pricing"])
def test_failed_status_rejects_success_only_fields(extra):
    value = payload(status="failed")
    value["entry"][0]["changes"][0]["value"]["statuses"][0][extra] = {"id": "x"}
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)


def test_null_status_key_is_not_silently_treated_as_message_only():
    value = payload()
    body = value["entry"][0]["changes"][0]["value"]
    body["statuses"] = None
    body["messages"] = [{"type": "text"}]
    raw, signature = signed(value)
    with pytest.raises(ValueError, match="whatsapp_status_payload_unsupported"):
        extract_signed_whatsapp_delivery_status(raw, signature, app_secret=SECRET)
