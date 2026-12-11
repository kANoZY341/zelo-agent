"""Mock-only Gmail and Microsoft Graph reads retain untrusted message shape."""

import asyncio
import base64

import httpx
import pytest

from app.email_provider_read import read_untrusted_provider_email

SECRET = b"s" * 32
MESSAGE = (
    b"From: Sender <sender@example.com>\r\n"
    b"Message-ID: <hello@example.com>\r\n"
    b"In-Reply-To: <parent@example.com>\r\n"
    b"References: <parent@example.com>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\nHello from the mailbox.\r\n"
)


def run(
    *, provider, provider_message_id, handler, transport=None, token="mock-token", immutable=False
):
    return asyncio.run(
        read_untrusted_provider_email(
            provider=provider,
            provider_message_id=provider_message_id,
            access_token=token,
            account_secret=SECRET,
            transport=transport if transport is not None else httpx.MockTransport(handler),
            microsoft_id_is_immutable=immutable,
        )
    )


def test_gmail_raw_read_is_bounded_and_inert():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "18abc",
                "threadId": "thread-1",
                "internalDate": "1764870000000",
                "raw": base64.urlsafe_b64encode(MESSAGE).decode().rstrip("="),
            },
        )

    result = run(provider="gmail", provider_message_id="18abc", handler=handler)
    assert len(requests) == 1
    assert str(requests[0].url) == (
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/18abc?format=raw"
    )
    assert requests[0].headers["authorization"] == "Bearer mock-token"
    assert requests[0].headers["accept-encoding"] == "identity"
    assert result.text == "Hello from the mailbox."
    assert len(result.sender_key) == 64
    assert "sender@example.com" not in repr(result)
    assert result.hints.in_reply_to_key == result.hints.reference_keys[-1]
    assert len(result.provider_message_key) == 64
    assert len(result.provider_thread_key) == 64
    assert not result.provider_authenticated
    assert not result.thread_verified
    assert not result.mind_admission_authority
    assert not result.delivery_authority


def test_microsoft_metadata_and_mime_must_agree():
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "id+/=",
                    "conversationId": "conv+/=",
                    "internetMessageId": "<hello@example.com>",
                    "receivedDateTime": "2026-12-05T12:00:00Z",
                },
            )
        return httpx.Response(200, content=MESSAGE)

    result = run(provider="microsoft", provider_message_id="id+/=", handler=handler, immutable=True)
    assert len(requests) == 2
    assert requests[0].url.host == requests[1].url.host == "graph.microsoft.com"
    assert requests[0].url.raw_path.startswith(b"/v1.0/me/messages/id%2B%2F%3D?")
    assert requests[1].url.raw_path == b"/v1.0/me/messages/id%2B%2F%3D/$value"
    assert all(request.headers["prefer"] == 'IdType="ImmutableId"' for request in requests)
    assert result.text == "Hello from the mailbox."
    assert len(result.sender_key) == 64
    assert result.provider_received_at.isoformat() == "2026-12-05T12:00:00+00:00"
    assert not result.provider_authenticated and not result.thread_verified


@pytest.mark.parametrize(
    "provider,provider_message_id,token,immutable",
    [
        ("other", "abc", "token", False),
        ("gmail", "..", "token", False),
        ("gmail", "a\n", "token", False),
        ("microsoft", "a" * 503, "token", True),
        ("gmail", "abc", "bad token", False),
    ],
)
def test_preflight_refuses_without_request(provider, provider_message_id, token, immutable):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200)

    with pytest.raises(ValueError):
        run(
            provider=provider,
            provider_message_id=provider_message_id,
            token=token,
            handler=handler,
            immutable=immutable,
        )
    assert calls == []


def test_live_transport_is_refused_before_request():
    with pytest.raises(ValueError, match="email_provider_transport_invalid"):
        run(
            provider="gmail",
            provider_message_id="abc",
            handler=lambda request: httpx.Response(200),
            transport=httpx.AsyncHTTPTransport(),
        )


def test_microsoft_requires_immutable_id_contract_before_request():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200)

    with pytest.raises(ValueError, match="email_provider_identifier_kind_invalid"):
        run(provider="microsoft", provider_message_id="abc", handler=handler)
    assert calls == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://example.com/"}),
        httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"x"),
        httpx.Response(200, content=b"x" * (384 * 1024 + 1)),
        httpx.Response(200, headers={"content-length": "9" * 30}, content=b"x"),
        httpx.Response(200, json={"id": "different"}),
        httpx.Response(
            200,
            content=(
                b'{"id":"abc","id":"abc","threadId":"thread","internalDate":"1","raw":"TQ=="}'
            ),
        ),
        httpx.Response(
            200,
            json={"id": "abc", "threadId": "thread", "internalDate": "1", "raw": "@@"},
        ),
    ],
)
def test_gmail_rejects_untrusted_response_shapes(response):
    with pytest.raises(ValueError):
        run(provider="gmail", provider_message_id="abc", handler=lambda request: response)


def test_graph_rejects_metadata_mime_message_id_conflict():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "id": "abc",
                    "conversationId": "thread",
                    "internetMessageId": "<different@example.com>",
                    "receivedDateTime": "2026-12-05T12:00:00Z",
                },
            )
        return httpx.Response(200, content=MESSAGE)

    with pytest.raises(ValueError, match="email_provider_message_identity_conflict"):
        run(provider="microsoft", provider_message_id="abc", handler=handler, immutable=True)
    assert calls == 2


def test_graph_refuses_oversized_mime_after_valid_metadata():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "id": "abc",
                    "conversationId": "thread",
                    "internetMessageId": "<hello@example.com>",
                    "receivedDateTime": "2026-12-05T12:00:00Z",
                },
            )
        return httpx.Response(200, content=b"x" * (256 * 1024 + 1))

    with pytest.raises(ValueError, match="email_provider_response_invalid"):
        run(provider="microsoft", provider_message_id="abc", handler=handler, immutable=True)
