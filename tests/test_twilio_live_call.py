"""The Twilio Call resource check is fixed-host, bounded and read-only."""

import asyncio

import httpx
import pytest

from app.twilio_live_call import verify_live_twilio_call

ACCOUNT = "AC" + "a" * 32
CALL = "CA" + "b" * 32


def _check(transport):
    return asyncio.run(
        verify_live_twilio_call(
            account_sid=ACCOUNT,
            call_sid=CALL,
            caller="+14158675310",
            called="+18005551212",
            auth_token=b"offline-test-token",
            _transport=transport,
        )
    )


def test_redirect_never_reaches_second_host():
    seen = []

    def redirect(request):
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://other.example/steal"})

    with pytest.raises(PermissionError, match="twilio_call_resource_unavailable"):
        _check(httpx.MockTransport(redirect))
    assert len(seen) == 1
    assert seen[0].url.host == "api.twilio.com"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"x" * 8193, headers={"content-type": "application/json"}),
        httpx.Response(
            200,
            content=b'{"sid":"one","sid":"two"}',
            headers={"content-type": "application/json"},
        ),
        httpx.Response(200, content=b"{}", headers={"content-type": "text/html"}),
    ],
)
def test_invalid_resource_shape_is_refused(response):
    expected = (
        "twilio_call_resource_unavailable"
        if response.headers.get("content-type") == "text/html"
        else "twilio_call_resource_invalid"
    )
    with pytest.raises((PermissionError, ValueError), match=expected):
        _check(httpx.MockTransport(lambda request: response))
