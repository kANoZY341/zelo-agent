"""Signed voice-note shape is inert until provider media and account qualification."""

import copy
import hashlib
import hmac
import json

import pytest

from app.whatsapp_voice_note_events import extract_signed_whatsapp_voice_note_event

SECRET = bytes(range(32))


def payload() -> dict:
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
                            "contacts": [{"wa_id": "15550001111"}],
                            "messages": [
                                {
                                    "from": "15550001111",
                                    "id": "wamid.HBgLNTQ5MTExAA==",
                                    "timestamp": "1760000000",
                                    "type": "audio",
                                    "audio": {
                                        "id": "123456789012345",
                                        "mime_type": "audio/ogg; codecs=opus",
                                        "sha256": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                                        "voice": True,
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def signed(value: dict | bytes, *, signature: str | None = None):
    raw = (
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if isinstance(value, dict)
        else value
    )
    header = "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
    return extract_signed_whatsapp_voice_note_event(
        raw, header if signature is None else signature, app_secret=SECRET
    )


def test_signed_voice_note_is_inert_media_metadata_only():
    event = signed(payload())
    assert event.waba_id == "123456789012"
    assert event.phone_number_id == "987654321"
    assert event.sender_wa_id == "15550001111"
    assert event.message_id.startswith("wamid.")
    assert event.media_id == "123456789012345"
    assert event.media_sha256 == bytes(32)
    assert event.mime_type == "audio/ogg; codecs=opus"
    assert not event.provider_account_approved
    assert not event.media_download_authority
    assert not event.execution_authority
    assert not event.delivery_authority
    for private in (event.waba_id, event.sender_wa_id, event.message_id, event.media_id):
        assert private not in repr(event)


def test_signature_rejection_precedes_json_parsing():
    with pytest.raises(ValueError, match="signature_invalid"):
        signed(b"not-json", signature="sha256=" + "0" * 64)


def test_status_only_notification_is_not_a_voice_note():
    item = payload()
    value = item["entry"][0]["changes"][0]["value"]
    del value["messages"]
    value["statuses"] = [{"id": "wamid.HBg", "status": "delivered"}]
    assert signed(item) is None


def test_signature_is_bound_to_exact_raw_json_bytes():
    item = payload()
    raw = json.dumps(item, separators=(", ", ": ")).encode("utf-8")
    changed = json.dumps(item, separators=(",", ":")).encode("utf-8")
    signature = "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
    assert signed(raw, signature=signature).media_id == "123456789012345"
    with pytest.raises(ValueError, match="signature_invalid"):
        signed(changed, signature=signature)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda x: x.update(object="page"),
        lambda x: x["entry"].append(copy.deepcopy(x["entry"][0])),
        lambda x: x["entry"][0]["changes"][0]["value"].update(statuses=[{}]),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"].append(
            copy.deepcopy(x["entry"][0]["changes"][0]["value"]["messages"][0])
        ),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0].update(type="text"),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0].update(text={"body": "hey"}),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0].update(timestamp="0"),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0]["audio"].update(voice=False),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0]["audio"].update(
            mime_type="audio/mpeg"
        ),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0]["audio"].update(
            sha256="not-a-digest"
        ),
        lambda x: x["entry"][0]["changes"][0]["value"]["messages"][0]["audio"].update(
            id="../private"
        ),
        lambda x: x["entry"][0]["changes"][0]["value"]["contacts"][0].update(wa_id="15559999999"),
    ],
)
def test_unsupported_voice_note_shapes_fail_closed(mutator):
    item = payload()
    mutator(item)
    with pytest.raises(ValueError, match="whatsapp_voice_note_payload_unsupported"):
        signed(item)


@pytest.mark.parametrize(
    "raw",
    [
        b"not JSON",
        b'{"object":"a","object":"b"}',
        b'{"entry":NaN}',
        b"\xff\xfe",
    ],
)
def test_malformed_signed_json_is_rejected(raw):
    with pytest.raises(ValueError, match="whatsapp_voice_note_payload"):
        signed(raw)
