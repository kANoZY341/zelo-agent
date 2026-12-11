"""Connected inbox discovery uses fixed hosts and remains non-authoritative."""

import asyncio

import httpx
import pytest

from app.email_connected_discovery import discover_connected_email_inbox_page

_REAL_ASYNC_CLIENT = httpx.AsyncClient
SECRET = b"s" * 32


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_connected_inbox_page_keeps_ids_transient_and_untrusted(monkeypatch, provider):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        if provider == "microsoft":
            assert request.headers["prefer"] == 'IdType="ImmutableId"'
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "message-1", "conversationId": "thread-1"}],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
                        "?$select=id,conversationId&$top=50&$skip=50"
                    ),
                },
            )
        return httpx.Response(
            200,
            json={
                "messages": [{"id": "message-1", "threadId": "thread-1"}],
                "nextPageToken": "opaque-next",
            },
        )

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.email_connected_discovery.httpx.AsyncClient", client)
    page = asyncio.run(
        discover_connected_email_inbox_page(
            provider=provider, access_token="test-token", account_secret=SECRET
        )
    )
    assert page.messages[0].provider_message_id == "message-1"
    assert page.messages[0].provider_thread_id == "thread-1"
    assert page.next_cursor
    assert not page.provider_authenticated and not page.selected_account_bound
    assert not page.mind_admission_authority and not page.delivery_authority
    assert "message-1" not in repr(page)
    assert len(requests) == 1
    request = requests[0]
    assert request.url.host == (
        "gmail.googleapis.com" if provider == "gmail" else "graph.microsoft.com"
    )
    assert request.url.path == (
        "/gmail/v1/users/me/messages"
        if provider == "gmail"
        else "/v1.0/me/mailFolders/inbox/messages"
    )

    asyncio.run(
        discover_connected_email_inbox_page(
            provider=provider,
            access_token="test-token",
            account_secret=SECRET,
            cursor=page.next_cursor,
        )
    )
    assert len(requests) == 2


def test_connected_discovery_refuses_cross_host_cursor_before_network(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"value": []})

    def client(**kwargs):
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.email_connected_discovery.httpx.AsyncClient", client)
    with pytest.raises(ValueError, match="email_discovery_cursor_invalid"):
        asyncio.run(
            discover_connected_email_inbox_page(
                provider="microsoft",
                access_token="test-token",
                account_secret=SECRET,
                cursor="https://other.example/v1.0/me/mailFolders/inbox/messages?$skip=50",
            )
        )
    assert requests == []
