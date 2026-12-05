"""Private bounded Meta media download candidate; no account or Mind authority."""

import asyncio
import base64
import binascii
import json
import re
from urllib.parse import urlsplit

import httpx

from app.whatsapp_text_events import _reject_duplicate_keys, _reject_json_constant
from app.whatsapp_voice_note_events import extract_signed_whatsapp_voice_note_event
from app.whatsapp_voice_note_media import (
    MAX_WHATSAPP_VOICE_NOTE_BYTES,
    DigestMatchedVoiceNoteMedia,
)
from app.whatsapp_voice_note_stream import match_streamed_whatsapp_voice_note_media

MAX_MEDIA_METADATA_BYTES = 8192
MEDIA_DOWNLOAD_DEADLINE_SECONDS = 90
_GRAPH_VERSION = re.compile(r"v[0-9]{1,2}\.[0-9]{1,2}\Z", re.ASCII)
_HEX_DIGITS = frozenset("0123456789abcdef")
_MEDIA_MIME = frozenset({"audio/ogg", "audio/ogg; codecs=opus", "audio/ogg;codecs=opus"})
_MEDIA_HOST = "lookaside.fbsbx.com"
_MEDIA_PATH = "/whatsapp_business/attachments/"


def _token(value: str) -> str:
    if (
        type(value) is not str
        or not 32 <= len(value) <= 4096
        or not value.isascii()
        or any(char.isspace() for char in value)
    ):
        raise ValueError("whatsapp_media_token_invalid")
    return value


def _media_url(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 4096:
        raise ValueError("whatsapp_media_url_invalid")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("whatsapp_media_url_invalid") from None
    if (
        parsed.scheme != "https"
        or parsed.netloc != _MEDIA_HOST
        or parsed.path != _MEDIA_PATH
        or not parsed.query
        or parsed.fragment
        or any(ord(character) < 33 or ord(character) > 126 for character in value)
    ):
        raise ValueError("whatsapp_media_url_invalid")
    return value


def _sha256(value: object) -> bytes:
    if type(value) is not str:
        raise ValueError("whatsapp_media_metadata_invalid")
    if len(value) == 64 and all(char in _HEX_DIGITS for char in value):
        return bytes.fromhex(value)
    if len(value) == 44:
        try:
            decoded = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("whatsapp_media_metadata_invalid") from None
        if len(decoded) == 32 and base64.b64encode(decoded).decode("ascii") == value:
            return decoded
    raise ValueError("whatsapp_media_metadata_invalid")


async def _bounded_json(response: httpx.Response) -> dict[str, object]:
    if response.status_code != 200:
        raise RuntimeError("whatsapp_media_metadata_failed")
    if (
        response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise ValueError("whatsapp_media_metadata_invalid")
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise ValueError("whatsapp_media_metadata_invalid")
    declared = response.headers.get("content-length")
    if declared is not None and (
        len(declared) > 5
        or not declared.isascii()
        or not declared.isdecimal()
        or int(declared) > MAX_MEDIA_METADATA_BYTES
    ):
        raise ValueError("whatsapp_media_metadata_invalid")
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=4096):
        if len(chunk) > MAX_MEDIA_METADATA_BYTES - len(body):
            raise ValueError("whatsapp_media_metadata_invalid")
        body.extend(chunk)
    try:
        result = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ValueError("whatsapp_media_metadata_invalid") from None
    if type(result) is not dict:
        raise ValueError("whatsapp_media_metadata_invalid")
    return result


async def download_signed_whatsapp_voice_note(
    raw_body: bytes,
    signature_header: str,
    *,
    app_secret: bytes,
    access_token: str,
    graph_version: str,
    _transport: httpx.AsyncBaseTransport | None = None,
) -> DigestMatchedVoiceNoteMedia | None:
    """Fetch signed-claim media with a caller-supplied token, but grant no authority.

    A live adapter must still prove Meta account ownership, select the current
    account, bind a thread, and qualify decoding/transcription/Mind admission.
    """

    token = _token(access_token)
    if type(graph_version) is not str or _GRAPH_VERSION.fullmatch(graph_version) is None:
        raise ValueError("whatsapp_media_graph_version_invalid")
    event = extract_signed_whatsapp_voice_note_event(
        raw_body, signature_header, app_secret=app_secret
    )
    if event is None:
        return None
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept-Encoding": "identity",
    }
    try:
        async with asyncio.timeout(MEDIA_DOWNLOAD_DEADLINE_SECONDS):
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=_transport,
            ) as client:
                metadata_url = f"https://graph.facebook.com/{graph_version}/{event.media_id}"
                async with client.stream(
                    "GET", metadata_url, headers={**headers, "Accept": "application/json"}
                ) as response:
                    metadata = await _bounded_json(response)
                if (
                    metadata.get("messaging_product") != "whatsapp"
                    or metadata.get("id") != event.media_id
                ):
                    raise ValueError("whatsapp_media_metadata_invalid")
                media_url = _media_url(metadata.get("url"))
                declared_size = metadata.get("file_size")
                if type(declared_size) is str:
                    if (
                        not 1 <= len(declared_size) <= 8
                        or not declared_size.isascii()
                        or not declared_size.isdecimal()
                    ):
                        raise ValueError("whatsapp_media_metadata_invalid")
                    size = int(declared_size)
                elif type(declared_size) is int:
                    size = declared_size
                else:
                    raise ValueError("whatsapp_media_metadata_invalid")
                if not 1 <= size <= MAX_WHATSAPP_VOICE_NOTE_BYTES:
                    raise ValueError("whatsapp_media_metadata_invalid")
                mime = metadata.get("mime_type")
                if type(mime) is not str or mime.strip().lower() not in _MEDIA_MIME:
                    raise ValueError("whatsapp_media_metadata_invalid")
                if _sha256(metadata.get("sha256")) != event.media_sha256:
                    raise ValueError("whatsapp_media_metadata_digest_mismatch")
                async with client.stream(
                    "GET", media_url, headers={**headers, "Accept": "audio/ogg"}
                ) as response:
                    if response.status_code != 200:
                        raise RuntimeError("whatsapp_media_download_failed")
                    if (
                        response.headers.get("content-encoding", "identity").strip().lower()
                        != "identity"
                    ):
                        raise ValueError("whatsapp_media_encoding_invalid")
                    content_length = response.headers.get("content-length")
                    if content_length is not None and content_length != str(size):
                        raise ValueError("whatsapp_media_length_mismatch")
                    result = await match_streamed_whatsapp_voice_note_media(
                        event,
                        response.aiter_bytes(chunk_size=8192),
                        content_type=response.headers.get("content-type", ""),
                        content_length=str(size),
                    )
                    return result
    except (TimeoutError, httpx.TimeoutException):
        raise RuntimeError("whatsapp_media_download_timeout") from None
    except httpx.RequestError:
        raise RuntimeError("whatsapp_media_download_unavailable") from None
