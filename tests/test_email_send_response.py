"""Provider send responses are untrusted acceptance shapes, never delivery."""

import json

import pytest

from app.channel_contracts import derive_opaque_channel_key
from app.email_send_response import classify_untrusted_email_send_response

SECRET = b"s" * 32


def classify(provider, status, body):
    return classify_untrusted_email_send_response(
        provider=provider, http_status=status, raw_body=body, account_secret=SECRET
    )


def test_gmail_message_response_is_only_an_accepted_shape():
    body = json.dumps({"id": "18abc", "threadId": "thread-1"}).encode()
    result = classify("gmail", 200, body)
    assert result.provider == "gmail"
    assert result.outcome == "accepted_shape"
    assert result.http_status == 200
    assert len(result.provider_message_key) == 64
    assert len(result.provider_thread_key) == 64
    assert result.provider_message_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="message", raw_identifier="gmail:18abc"
    )
    assert result.provider_thread_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="thread", raw_identifier="gmail:thread-1"
    )
    assert not result.provider_authenticated
    assert not result.transport_authority
    assert not result.delivery_confirmed
    assert "18abc" not in repr(result)


def test_graph_202_has_no_message_link_and_is_not_delivery():
    result = classify("microsoft", 202, b"")
    assert result.outcome == "accepted_shape"
    assert result.provider_message_key is None
    assert result.provider_thread_key is None
    assert not result.provider_authenticated
    assert not result.delivery_confirmed


@pytest.mark.parametrize(
    "provider,status,body,outcome",
    [
        ("gmail", None, None, "no_response"),
        ("microsoft", None, b"", "no_response"),
        ("gmail", 429, b"rate limited", "http_failure"),
        ("microsoft", 503, b"unavailable", "http_failure"),
        ("microsoft", 202, b"{}", "invalid_success_shape"),
        ("gmail", 200, b"{}", "invalid_success_shape"),
        ("gmail", 200, b'{"id":"a","id":"a","threadId":"b"}', "invalid_success_shape"),
        ("gmail", 200, b'{"id":"a","threadId":"b","error":"x"}', "invalid_success_shape"),
        ("gmail", 200, b'{"id":"a","threadId":"b","other":NaN}', "invalid_success_shape"),
        ("gmail", 200, b'{"id":"a","threadId":"b","other":' + b"[" * 2000, "invalid_success_shape"),
    ],
)
def test_uncertain_or_malformed_responses_never_become_delivery(provider, status, body, outcome):
    result = classify(provider, status, body)
    assert result.outcome == outcome
    assert not result.delivery_confirmed
    assert not result.transport_authority
    assert result.provider_message_key is None


@pytest.mark.parametrize(
    "provider,status,body",
    [
        ("other", 200, b"{}"),
        ("gmail", True, b"{}"),
        ("gmail", 200, b"x" * 8193),
        ("gmail", None, b"some body"),
        ("gmail", 200, "not bytes"),
    ],
)
def test_invalid_caller_inputs_refuse(provider, status, body):
    with pytest.raises(ValueError):
        classify(provider, status, body)


def test_invalid_identity_secret_refuses_before_classification():
    with pytest.raises(ValueError, match="channel_identity_secret_invalid"):
        classify_untrusted_email_send_response(
            provider="microsoft", http_status=202, raw_body=b"", account_secret=b"short"
        )
