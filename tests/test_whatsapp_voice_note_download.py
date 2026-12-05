"""Private Meta media candidate bounds URL, bytes, and signed digest."""

import asyncio
import base64
import gzip
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest

from app.whatsapp_voice_note_download import download_signed_whatsapp_voice_note

APP_SECRET = bytes(range(32))
TOKEN = "token-placeholder-abcdefghijklmnopqrstuvwxyz"
AUDIO = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()
MEDIA_ID = "123456789012345"
MEDIA_URL = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=123&hash=abc"


def signed_event(*, status_only=False):
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": "987654321"},
    }
    if status_only:
        value["statuses"] = [{"status": "sent"}]
    else:
        value["messages"] = [
            {
                "from": "15550001111",
                "id": "wamid.HBgLNTQ5MTExAA==",
                "timestamp": "1793880000",
                "type": "audio",
                "audio": {
                    "id": MEDIA_ID,
                    "mime_type": "audio/ogg; codecs=opus",
                    "sha256": base64.b64encode(hashlib.sha256(AUDIO).digest()).decode(),
                    "voice": True,
                },
            }
        ]
    raw = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [{"id": "123456789012", "changes": [{"field": "messages", "value": value}]}],
        },
        separators=(",", ":"),
    ).encode()
    signature = "sha256=" + hmac.new(APP_SECRET, raw, hashlib.sha256).hexdigest()
    return raw, signature


def metadata(**changes):
    value = {
        "messaging_product": "whatsapp",
        "url": MEDIA_URL,
        "mime_type": "audio/ogg; codecs=opus",
        "sha256": hashlib.sha256(AUDIO).hexdigest(),
        "file_size": str(len(AUDIO)),
        "id": MEDIA_ID,
    }
    value.update(changes)
    return value


def transport(
    *,
    meta=None,
    meta_body=None,
    meta_status=200,
    omit_meta_length=False,
    media=AUDIO,
    media_headers=None,
    media_status=200,
    omit_media_length=False,
):
    seen = []
    meta = metadata() if meta is None else meta

    def handler(request):
        seen.append(request)
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["accept-encoding"] == "identity"
        if request.url.host == "graph.facebook.com":
            assert request.url.path == f"/v24.0/{MEDIA_ID}"
            if meta_body is not None:
                response = httpx.Response(
                    meta_status, content=meta_body, headers={"content-type": "application/json"}
                )
            else:
                response = httpx.Response(meta_status, json=meta)
            if omit_meta_length:
                response.headers.pop("content-length", None)
            if meta_status == 302:
                response.headers["location"] = "https://evil.example/steal"
            return response
        assert request.url.host == "lookaside.fbsbx.com"
        headers = {"content-type": "audio/ogg", "content-length": str(len(media))}
        headers.update(media_headers or {})
        response = httpx.Response(media_status, content=media, headers=headers)
        if omit_media_length:
            response.headers.pop("content-length", None)
        return response

    return httpx.MockTransport(handler), seen


def run(raw, signature, mock, *, token=TOKEN, version="v24.0"):
    return asyncio.run(
        download_signed_whatsapp_voice_note(
            raw,
            signature,
            app_secret=APP_SECRET,
            access_token=token,
            graph_version=version,
            _transport=mock,
        )
    )


def test_download_matches_signed_digest_after_two_bounded_requests():
    raw, signature = signed_event()
    mock, seen = transport()
    result = run(raw, signature, mock)
    assert result.audio == AUDIO
    assert not result.provider_account_approved
    assert not result.media_decode_authority
    assert not result.mind_admission_authority
    assert len(seen) == 2
    assert TOKEN not in repr(result)


def test_media_without_content_length_uses_bounded_metadata_size():
    raw, signature = signed_event()
    mock, seen = transport(omit_media_length=True)
    assert run(raw, signature, mock).audio == AUDIO
    assert len(seen) == 2


def test_status_only_and_bad_signature_make_no_request():
    raw, signature = signed_event(status_only=True)
    mock, seen = transport()
    assert run(raw, signature, mock) is None
    assert seen == []
    raw, signature = signed_event()
    with pytest.raises(ValueError, match="signature_invalid"):
        run(raw + b" ", signature, mock)
    assert seen == []


@pytest.mark.parametrize(
    "url",
    [
        "http://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
        "https://evil.example/whatsapp_business/attachments/?mid=1",
        "https://lookaside.fbsbx.com.evil.example/whatsapp_business/attachments/?mid=1",
        "https://user@lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
        "https://lookaside.fbsbx.com:444/whatsapp_business/attachments/?mid=1",
        "https://lookaside.fbsbx.com/other/?mid=1",
        "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1#fragment",
    ],
)
def test_untrusted_metadata_url_cannot_receive_token(url):
    raw, signature = signed_event()
    mock, seen = transport(meta=metadata(url=url))
    with pytest.raises(ValueError, match="whatsapp_media_url_invalid"):
        run(raw, signature, mock)
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"id": "123456789012346"}, "metadata_invalid"),
        ({"sha256": "0" * 64}, "digest_mismatch"),
        ({"file_size": str(12 * 1024 * 1024 + 1)}, "metadata_invalid"),
        ({"file_size": "1x"}, "metadata_invalid"),
        ({"mime_type": "text/plain"}, "metadata_invalid"),
    ],
)
def test_bad_metadata_refused_before_media_download(changes, error):
    raw, signature = signed_event()
    mock, seen = transport(meta=metadata(**changes))
    with pytest.raises(ValueError, match=error):
        run(raw, signature, mock)
    assert len(seen) == 1


def test_oversize_metadata_and_graph_redirect_stop_before_media_request():
    raw, signature = signed_event()
    mock, seen = transport(meta_body=b"x" * 8193, omit_meta_length=True)
    with pytest.raises(ValueError, match="whatsapp_media_metadata_invalid"):
        run(raw, signature, mock)
    assert len(seen) == 1
    mock, seen = transport(meta_status=302)
    with pytest.raises(RuntimeError, match="whatsapp_media_metadata_failed"):
        run(raw, signature, mock)
    assert len(seen) == 1


def test_media_redirect_encoding_length_and_digest_fail_closed():
    raw, signature = signed_event()
    for media_status, media_headers, media, error in (
        (302, {}, AUDIO, RuntimeError),
        (200, {"content-encoding": "gzip"}, gzip.compress(AUDIO), ValueError),
        (200, {"content-length": "1"}, AUDIO, ValueError),
        (200, {}, AUDIO + b"x", ValueError),
    ):
        mock, seen = transport(media_status=media_status, media_headers=media_headers, media=media)
        with pytest.raises(error):
            run(raw, signature, mock)
        assert len(seen) == 2
