"""Bounded mock inbox discovery supplies raw IDs only for later reads."""

import asyncio
import json

import httpx
import pytest

from app.channel_contracts import derive_opaque_channel_key
from app.email_provider_discovery import discover_untrusted_email_inbox_page

SECRET = b"s" * 32
GRAPH_PAGE_2 = (
    "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
    "?$select=id,conversationId&$top=50&$skip=50"
)


def run(provider, handler, **changes):
    arguments = dict(
        provider=provider,
        access_token="mock-token",
        account_secret=SECRET,
        transport=httpx.MockTransport(handler),
    )
    arguments.update(changes)
    return asyncio.run(discover_untrusted_email_inbox_page(**arguments))


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_one_inbox_page_has_fixed_host_opaque_ids_and_no_authority(provider):
    requests = []

    def handler(request):
        requests.append(request)
        if provider == "gmail":
            return httpx.Response(
                200,
                json={
                    "messages": [{"id": "message-1", "threadId": "thread-1"}],
                    "nextPageToken": "cursor_2=",
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [{"id": "message-1", "conversationId": "thread-1"}],
                "@odata.nextLink": GRAPH_PAGE_2,
            },
        )

    page = run(provider, handler)
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].headers["authorization"] == "Bearer mock-token"
    assert requests[0].headers["accept-encoding"] == "identity"
    if provider == "gmail":
        assert str(requests[0].url) == (
            "https://gmail.googleapis.com/gmail/v1/users/me/messages?labelIds=INBOX&maxResults=50"
        )
        assert page.next_cursor == "cursor_2="
    else:
        assert str(requests[0].url) == (
            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
            "?$select=id,conversationId&$top=50"
        )
        assert requests[0].headers["prefer"] == 'IdType="ImmutableId"'
        assert page.next_cursor == GRAPH_PAGE_2
    assert page.provider == provider
    assert len(page.messages) == 1
    ref = page.messages[0]
    assert ref.provider_message_id == "message-1"
    assert ref.provider_thread_id == "thread-1"
    assert ref.provider_message_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="message", raw_identifier=f"{provider}:message-1"
    )
    assert ref.provider_thread_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="thread", raw_identifier=f"{provider}:thread-1"
    )
    assert not page.provider_authenticated
    assert not page.selected_account_bound
    assert not page.thread_verified
    assert not page.mind_admission_authority
    assert not page.delivery_authority
    assert "message-1" not in repr(page)
    assert "cursor" not in repr(page)


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_next_cursor_stays_on_fixed_provider_path(provider):
    requests = []
    cursor = "cursor_2=" if provider == "gmail" else GRAPH_PAGE_2

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "messages": [{"id": "message-2", "threadId": "thread-1"}]
                if provider == "gmail"
                else None,
                "value": [{"id": "message-2", "conversationId": "thread-1"}]
                if provider == "microsoft"
                else None,
            },
        )

    page = run(provider, handler, cursor=cursor)
    assert page.messages[0].provider_message_id == "message-2"
    assert page.next_cursor is None
    if provider == "gmail":
        assert requests[0].url.params["pageToken"] == "cursor_2="
    else:
        assert str(requests[0].url) == GRAPH_PAGE_2


def test_gmail_opaque_punctuation_cursor_is_encoded_on_fixed_path():
    cursor = "page+token/segment.=~?"
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "messages": [{"id": "message-3", "threadId": "thread-1"}],
                "nextPageToken": cursor,
            },
        )

    page = run("gmail", handler, cursor=cursor)
    assert page.next_cursor == cursor
    assert requests[0].url.host == "gmail.googleapis.com"
    assert requests[0].url.path == "/gmail/v1/users/me/messages"
    assert requests[0].url.params["pageToken"] == cursor
    assert requests[0].url.params["labelIds"] == "INBOX"


@pytest.mark.parametrize(
    "provider,changes",
    [
        ("other", {}),
        ("gmail", {"access_token": "bad token"}),
        ("gmail", {"account_secret": b"short"}),
        ("gmail", {"cursor": "bad\npage"}),
        (
            "microsoft",
            {"cursor": "https://evil.example/v1.0/me/mailFolders/inbox/messages?$skip=1"},
        ),
        ("microsoft", {"cursor": "https://graph.microsoft.com/v1.0/me/messages?$skip=1"}),
        (
            "microsoft",
            {"cursor": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skip=1"},
        ),
        (
            "microsoft",
            {
                "cursor": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$select=id,conversationId&$top=50&$skip=-1"
            },
        ),
        (
            "microsoft",
            {
                "cursor": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$expand=attachments&$skip=1"
            },
        ),
    ],
)
def test_bad_preflight_makes_no_request(provider, changes):
    requests = []
    with pytest.raises(ValueError):
        run(provider, lambda request: requests.append(request) or httpx.Response(200), **changes)
    assert requests == []


def test_real_transport_is_refused_before_request():
    transport = httpx.AsyncHTTPTransport()
    try:
        with pytest.raises(ValueError, match="email_discovery_transport_invalid"):
            run("gmail", lambda request: httpx.Response(200), transport=transport)
    finally:
        asyncio.run(transport.aclose())


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"id": "same", "threadId": "a"}, {"id": "same", "threadId": "b"}]},
        {"messages": [{"id": "bad\n", "threadId": "a"}]},
        {"messages": ["bad"]},
        {"messages": [], "nextPageToken": "cursor_2"},
        {"messages": [{"id": "a", "threadId": "b"}], "nextPageToken": "bad token"},
        {"messages": [{"id": "a", "threadId": "b"}], "nextPageToken": None},
        {"error": {"code": 200}, "messages": [{"id": "a", "threadId": "b"}]},
    ],
)
def test_malformed_gmail_page_is_refused(body):
    with pytest.raises(ValueError):
        run("gmail", lambda request: httpx.Response(200, json=body))


def test_duplicate_json_fields_and_graph_cross_host_next_link_are_refused():
    duplicate = b'{"messages":[],"messages":[]}'
    with pytest.raises(ValueError, match="email_provider_response_invalid"):
        run("gmail", lambda request: httpx.Response(200, content=duplicate))
    graph = {
        "value": [{"id": "a", "conversationId": "b"}],
        "@odata.nextLink": "https://evil.example/v1.0/me/mailFolders/inbox/messages?$skip=50",
    }
    with pytest.raises(ValueError, match="email_discovery_cursor_invalid"):
        run("microsoft", lambda request: httpx.Response(200, content=json.dumps(graph).encode()))
    graph["@odata.nextLink"] = (
        "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skip=50"
    )
    with pytest.raises(ValueError, match="email_discovery_cursor_invalid"):
        run("microsoft", lambda request: httpx.Response(200, json=graph))


def test_empty_inbox_is_valid_without_cursor():
    assert run("gmail", lambda request: httpx.Response(200, json={})).messages == ()
    assert run("microsoft", lambda request: httpx.Response(200, json={"value": []})).messages == ()
