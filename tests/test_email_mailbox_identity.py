"""Mock-only mailbox profile facts never become selected-account authority."""

import asyncio

import httpx
import pytest

from app.email_mailbox_identity import (
    UntrustedEmailMailboxIdentity,
    read_untrusted_email_mailbox_identity,
)

SECRET = b"s" * 32


def run(provider, handler, *, transport=None, token="mock-token", secret=SECRET):
    return asyncio.run(
        read_untrusted_email_mailbox_identity(
            provider=provider,
            access_token=token,
            account_secret=secret,
            transport=transport if transport is not None else httpx.MockTransport(handler),
        )
    )


@pytest.mark.parametrize(
    "provider,payload,url",
    [
        (
            "gmail",
            {"emailAddress": "Owner@Example.com", "historyId": "123"},
            "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        ),
        (
            "microsoft",
            {"id": "account-id", "mail": "Owner@Example.com"},
            "https://graph.microsoft.com/v1.0/me?$select=id,mail",
        ),
    ],
)
def test_fixed_host_profile_is_opaque_and_inert(provider, payload, url):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    result = run(provider, handler)
    assert len(requests) == 1
    assert requests[0].method == "GET" and str(requests[0].url) == url
    assert requests[0].headers["authorization"] == "Bearer mock-token"
    assert requests[0].headers["accept-encoding"] == "identity"
    assert len(result.account_key) == len(result.address_key) == 64
    assert result.account_key != result.address_key
    assert result == run(provider, handler)
    assert not result.provider_authenticated
    assert not result.selected_account_bound
    assert not result.mailbox_authority and not result.send_authority
    assert "Owner@Example.com" not in repr(result)


def test_provider_and_identity_secret_scope_keys():
    gmail = run("gmail", lambda request: httpx.Response(200, json={"emailAddress": "a@b.com"}))
    graph = run(
        "microsoft", lambda request: httpx.Response(200, json={"id": "a@b.com", "mail": "a@b.com"})
    )
    other_secret = run(
        "gmail",
        lambda request: httpx.Response(200, json={"emailAddress": "a@b.com"}),
        secret=b"t" * 32,
    )
    assert gmail.account_key != graph.account_key
    assert gmail.address_key != graph.address_key
    assert gmail.account_key != other_secret.account_key


def test_authority_flags_cannot_be_supplied_by_caller():
    with pytest.raises(TypeError):
        UntrustedEmailMailboxIdentity(
            provider="gmail",
            account_key="a" * 64,
            address_key="b" * 64,
            provider_authenticated=True,
        )


@pytest.mark.parametrize(
    "provider,payload",
    [
        ("gmail", {}),
        ("gmail", {"emailAddress": "a@.example.com"}),
        ("gmail", {"emailAddress": "a@host..com"}),
        ("gmail", {"emailAddress": "a.@example.com"}),
        ("gmail", {"emailAddress": "a@-host.com"}),
        ("gmail", {"emailAddress": "a@host.com", "error": {"code": 200}}),
        ("microsoft", {"id": "user"}),
        ("microsoft", {"id": "user", "mail": None}),
        ("microsoft", {"id": "..", "mail": "a@b.com"}),
    ],
)
def test_bad_profile_refused(provider, payload):
    with pytest.raises(ValueError):
        run(provider, lambda request: httpx.Response(200, json=payload))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://example.com"}),
        httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"x"),
        httpx.Response(200, content=b"x" * 8193),
        httpx.Response(200, content=b'{"emailAddress":"a@b.com","emailAddress":"a@b.com"}'),
        httpx.Response(200, content=b'{"emailAddress":"a@b.com","extra":NaN}'),
    ],
)
def test_response_refusals(response):
    with pytest.raises(ValueError):
        run("gmail", lambda request: response)


def test_live_transport_and_invalid_configuration_refused_before_request():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200)

    for provider, token, secret, transport in (
        ("other", "mock-token", SECRET, httpx.MockTransport(handler)),
        ("gmail", "bad token", SECRET, httpx.MockTransport(handler)),
        ("gmail", "mock-token", b"short", httpx.MockTransport(handler)),
        ("gmail", "mock-token", SECRET, httpx.AsyncHTTPTransport()),
    ):
        with pytest.raises(ValueError):
            run(provider, handler, token=token, secret=secret, transport=transport)
    assert requests == []
