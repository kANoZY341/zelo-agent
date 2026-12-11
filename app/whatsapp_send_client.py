"""Private one-use WhatsApp reply HTTP candidate; no live account assembly."""

import asyncio
import re

import httpx

from app.auth import OperatorPrincipal
from app.storage import SessionStore
from app.whatsapp_reply_intents import WhatsAppReplyIntentStore
from app.whatsapp_send_attempt import WhatsAppSendAttemptStore
from app.whatsapp_send_response import WhatsAppSendResponseObservation, WhatsAppSendResponseStore

MAX_SEND_RESPONSE_BYTES = 8192
MAX_WHATSAPP_TEXT_CHARS = 4096
SEND_DEADLINE_SECONDS = 45
_GRAPH_VERSION = re.compile(r"v[0-9]{1,2}\.[0-9]{1,2}\Z", re.ASCII)


def _configuration(token: str, graph_version: str, transport: httpx.MockTransport | None) -> None:
    if (
        type(token) is not str
        or not 32 <= len(token) <= 4096
        or not token.isascii()
        or any(character.isspace() for character in token)
        or type(graph_version) is not str
        or _GRAPH_VERSION.fullmatch(graph_version) is None
        or (transport is not None and type(transport) is not httpx.MockTransport)
    ):
        raise ValueError("whatsapp_send_client_configuration_invalid")


async def _response_bytes(response: httpx.Response) -> bytes | None:
    if response.status_code != 200:
        return None
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        return None
    declared = response.headers.get("content-length")
    if declared is not None and (
        not 1 <= len(declared) <= 5
        or not declared.isascii()
        or not declared.isdecimal()
        or int(declared) > MAX_SEND_RESPONSE_BYTES
    ):
        return None
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=4096):
        if len(chunk) > MAX_SEND_RESPONSE_BYTES - len(body):
            return None
        body.extend(chunk)
    return bytes(body)


async def send_one_approved_whatsapp_reply(
    database: SessionStore,
    intent_fingerprint: str,
    *,
    principal: OperatorPrincipal,
    app_secret: bytes,
    identity_secret: bytes,
    waba_id: str,
    phone_number_id: str,
    recipient_wa_id: str,
    inbound_message_id: str,
    access_token: str,
    graph_version: str,
    transport: httpx.MockTransport | None = None,
) -> WhatsAppSendResponseObservation:
    """Spend approval before one request; record response or unresolved send.

    An explicit MockTransport is for offline tests; without it, the fixed
    Graph endpoint is the only possible live destination. A later assembly
    must verify the token's actual Meta account and phone binding.
    """

    _configuration(access_token, graph_version, transport)
    projection_arguments = dict(
        principal=principal,
        app_secret=app_secret,
        identity_secret=identity_secret,
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        recipient_wa_id=recipient_wa_id,
        inbound_message_id=inbound_message_id,
    )
    preflight = WhatsAppReplyIntentStore(database).project_outbound(
        intent_fingerprint, **projection_arguments
    )
    if len(preflight.text) > MAX_WHATSAPP_TEXT_CHARS:
        raise ValueError("whatsapp_send_text_limit")
    claimed = WhatsAppSendAttemptStore(database).claim(
        intent_fingerprint,
        **projection_arguments,
    )
    projection = claimed.projection
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": projection.recipient_wa_id,
        "type": "text",
        "text": {"body": projection.text},
        "context": {"message_id": projection.inbound_message_id},
    }
    url = f"https://graph.facebook.com/{graph_version}/{projection.phone_number_id}/messages"
    status: int | None = None
    body: bytes | None = None
    try:
        async with asyncio.timeout(SEND_DEADLINE_SECONDS):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=20.0, write=15.0, pool=5.0),
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                async with client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    status = response.status_code
                    body = await _response_bytes(response)
    except (TimeoutError, httpx.RequestError):
        # A timeout or broken connection may occur after Meta accepted a send.
        # The durable claim is spent, and a second request is never attempted.
        status = None
        body = None
    return WhatsAppSendResponseStore(database).observe(
        intent_fingerprint,
        principal=principal,
        identity_secret=identity_secret,
        recipient_wa_id=recipient_wa_id,
        http_status=status,
        response_body=body,
    )
