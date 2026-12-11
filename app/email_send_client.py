"""Private one-shot Gmail or Graph sender after a durable Core send claim."""

import asyncio

import httpx

from app.auth import OperatorPrincipal
from app.email_provider_read import EmailProvider, _token
from app.email_send_attempt import EmailSendAttemptStore
from app.email_send_response import MAX_EMAIL_SEND_RESPONSE_BYTES
from app.email_send_response_store import EmailSendResponseStore, ObservedEmailSendResponse
from app.storage import SessionStore

_SEND_URLS = {
    "gmail": "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
    "microsoft": "https://graph.microsoft.com/v1.0/me/sendMail",
}


async def _post_once(
    *,
    url: str,
    token: str,
    content_type: str,
    body: bytes,
) -> tuple[int | None, bytes | None]:
    """Send once to an allowlisted host; bound the observed response bytes."""

    if type(url) is not str or url not in _SEND_URLS.values():
        raise ValueError("email_send_url_invalid")
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
            follow_redirects=False,
            trust_env=False,
            timeout=15,
        ) as client:
            async with asyncio.timeout(20):
                async with client.stream(
                    "POST", url, headers={"Content-Type": content_type}, content=body
                ) as response:
                    status = response.status_code
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        return status, b"\x00"
                    length = response.headers.get("content-length")
                    if length is not None and (
                        not length.isascii()
                        or not length.isdecimal()
                        or len(length) > 10
                        or int(length) > MAX_EMAIL_SEND_RESPONSE_BYTES
                    ):
                        return status, b"\x00"
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        size += len(chunk)
                        if size > MAX_EMAIL_SEND_RESPONSE_BYTES:
                            return status, b"\x00"
                        chunks.append(chunk)
                    return status, b"".join(chunks)
    except (TimeoutError, httpx.HTTPError):
        return None, None


async def send_one_approved_email_reply(
    database: SessionStore,
    intent_fingerprint: str,
    *,
    provider: EmailProvider,
    provider_message_id: str,
    access_token: str,
    account_secret: bytes,
    connector_identity: str,
    principal: OperatorPrincipal,
    microsoft_id_is_immutable: bool = False,
) -> ObservedEmailSendResponse:
    """Claim before one POST, then retain the bounded provider response shape.

    No request is retried after an uncertain outcome. This private adapter is
    not wired to an API route, account registry or credential store.
    """

    token = _token(access_token)
    expected_url = _SEND_URLS.get(provider) if type(provider) is str else None
    if expected_url is None:
        raise ValueError("email_send_provider_invalid")
    claimed = await EmailSendAttemptStore(database).claim(
        intent_fingerprint,
        provider=provider,
        provider_message_id=provider_message_id,
        access_token=token,
        account_secret=account_secret,
        connector_identity=connector_identity,
        principal=principal,
        microsoft_id_is_immutable=microsoft_id_is_immutable,
    )
    projection = claimed.projection
    if projection.provider != provider or projection.url != expected_url:
        raise ValueError("email_send_projection_invalid")
    status, body = await _post_once(
        url=expected_url,
        token=token,
        content_type=projection.content_type,
        body=projection.body,
    )
    return EmailSendResponseStore(database).observe(
        intent_fingerprint,
        provider=provider,
        account_secret=account_secret,
        http_status=status,
        response_body=body,
        principal=principal,
    )
