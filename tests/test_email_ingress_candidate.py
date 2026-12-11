"""Mock-only email profile/message composition remains untrusted."""

import asyncio
import base64
import hashlib

import httpx
import pytest

from app.channel_contracts import derive_opaque_channel_key
from app.email_ingress_candidate import read_untrusted_email_ingress_candidate

SECRET = b"s" * 32
MESSAGE = (
    b"From: Sender <sender@example.com>\r\n"
    b"Message-ID: <hello@example.com>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\nHello from the mailbox.\r\n"
)


def run(provider, handler, **changes):
    arguments = dict(
        provider=provider,
        provider_message_id="message-1",
        access_token="mock-token",
        account_secret=SECRET,
        transport=httpx.MockTransport(handler),
        microsoft_id_is_immutable=provider == "microsoft",
    )
    arguments.update(changes)
    return asyncio.run(read_untrusted_email_ingress_candidate(**arguments))


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_profile_and_message_form_only_untrusted_envelope(provider):
    requests = []

    def handler(request):
        requests.append(request)
        if provider == "gmail":
            if request.url.path.endswith("/profile"):
                return httpx.Response(200, json={"emailAddress": "Zelo@EXAMPLE.COM"})
            return httpx.Response(
                200,
                json={
                    "id": "message-1",
                    "threadId": "thread-1",
                    "internalDate": "1764870000000",
                    "raw": base64.urlsafe_b64encode(MESSAGE).decode().rstrip("="),
                },
            )
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"id": "account-1", "mail": "Zelo@EXAMPLE.COM"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=MESSAGE)
        return httpx.Response(
            200,
            json={
                "id": "message-1",
                "conversationId": "thread-1",
                "internetMessageId": "<hello@example.com>",
                "receivedDateTime": "2026-12-05T12:00:00Z",
            },
        )

    result = run(provider, handler)
    assert len(requests) == (2 if provider == "gmail" else 3)
    assert all(request.headers["authorization"] == "Bearer mock-token" for request in requests)
    assert all(
        request.url.host in ("gmail.googleapis.com", "graph.microsoft.com") for request in requests
    )
    assert result.ingress.channel == "email"
    assert result.ingress.account_key == result.mailbox.account_key
    assert result.ingress.sender_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="sender", raw_identifier="sender@example.com"
    )
    assert result.ingress.text == "Hello from the mailbox."
    assert result.ingress.text_sha256 == hashlib.sha256(b"Hello from the mailbox.").hexdigest()
    assert result.ingress.thread_key != result.ingress.message_key
    assert result.hints.message_key != result.ingress.message_key
    assert not result.provider_authenticated
    assert not result.selected_account_bound
    assert not result.thread_verified
    assert not result.mind_admission_authority
    assert not result.delivery_authority
    assert "Hello from the mailbox" not in repr(result)
    assert "sender@example.com" not in repr(result)


@pytest.mark.parametrize(
    "changes",
    [
        {"provider_message_id": ".."},
        {"access_token": "bad token"},
        {"account_secret": b"short"},
        {"microsoft_id_is_immutable": True},
        {"transport": httpx.AsyncHTTPTransport()},
    ],
)
def test_invalid_preflight_never_reads_profile(changes):
    requests = []
    with pytest.raises(ValueError):
        run("gmail", lambda request: requests.append(request) or httpx.Response(200), **changes)
    assert requests == []


def test_invalid_profile_stops_before_message_read():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"emailAddress": "invalid"})

    with pytest.raises(ValueError, match="email_mailbox_address_invalid"):
        run("gmail", handler)
    assert len(requests) == 1
    assert requests[0].url.path.endswith("/profile")


def test_ambiguous_sender_refuses_envelope():
    requests = []
    ambiguous = MESSAGE.replace(b"Sender <sender@example.com>", b"sender@example.com,")

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "zelo@example.com"})
        return httpx.Response(
            200,
            json={
                "id": "message-1",
                "threadId": "thread-1",
                "internalDate": "1764870000000",
                "raw": base64.urlsafe_b64encode(ambiguous).decode().rstrip("="),
            },
        )

    with pytest.raises(ValueError, match="email_text_sender_invalid"):
        run("gmail", handler)
    assert len(requests) == 2
