"""Offline Twilio signature and call claims never become call authority."""

import base64
import hashlib
import hmac
from urllib.parse import urlencode

import pytest

from app.twilio_voice_shape import (
    derive_twilio_account_number_keys,
    project_signed_twilio_voice_call,
    verify_twilio_voice_form,
)

URL = "https://example.com/zelo/voice?version=1"
AUTH_TOKEN = b"offline-fixture-token"
IDENTITY = b"i" * 32
FIELDS = {
    "AccountSid": "AC" + "a" * 32,
    "CallSid": "CA" + "b" * 32,
    "From": "+14158675310",
    "To": "+18005551212",
    "Direction": "inbound",
    "CallStatus": "ringing",
    "ApiVersion": "2010-04-01",
}


def signed(fields=None, *, url=URL):
    fields = FIELDS if fields is None else fields
    body = urlencode(fields).encode("ascii")
    material = url + "".join(name + fields[name] for name in sorted(fields))
    signature = base64.b64encode(hmac.new(AUTH_TOKEN, material.encode(), hashlib.sha1).digest())
    return body, signature.decode("ascii")


def project(fields=None, *, url=URL, identity=IDENTITY):
    body, signature = signed(fields, url=url)
    return project_signed_twilio_voice_call(
        public_url=url,
        raw_body=body,
        signature=signature,
        auth_token=AUTH_TOKEN,
        identity_secret=identity,
    )


def test_official_twilio_hmac_vector_with_query_and_post_fields():
    # https://www.twilio.com/docs/usage/security#explore-the-algorithm-yourself
    url = "https://example.com/myapp.php?foo=1&bar=2"
    fields = {
        "CallSid": "CA1234567890ABCDE",
        "Caller": "+14158675310",
        "Digits": "1234",
        "From": "+14158675310",
        "To": "+18005551212",
    }
    body = urlencode(fields).encode("ascii")
    assert (
        verify_twilio_voice_form(
            public_url=url,
            raw_body=body,
            signature="L/OH5YylLD5NRKLltdqwSvS0BnU=",
            auth_token=b"12345",
        )
        == fields
    )


def test_signed_call_is_opaque_inert_and_exact_repeat_stable():
    first = project()
    assert derive_twilio_account_number_keys(
        account_sid=FIELDS["AccountSid"],
        called_number=FIELDS["To"],
        identity_secret=IDENTITY,
    ) == (first.account_key, first.called_key)
    assert first == project()
    assert first.status == "ringing"
    assert all(
        len(key) == 64
        for key in (
            first.account_key,
            first.call_key,
            first.caller_key,
            first.called_key,
            first.event_key,
        )
    )
    assert not first.provider_authenticated
    assert not first.call_bound
    assert not first.mind_admission_authority
    assert not first.transport_authority
    assert FIELDS["From"] not in repr(first)

    changed = project({**FIELDS, "CallStatus": "completed"})
    assert changed.call_key == first.call_key
    assert changed.event_key != first.event_key
    other_account = project({**FIELDS, "AccountSid": "AC" + "c" * 32})
    assert other_account.call_key != first.call_key
    assert other_account.caller_key != first.caller_key


def test_changed_url_body_or_signature_refused():
    body, signature = signed()
    for url, payload, supplied in (
        (URL + "&extra=1", body, signature),
        (URL, body + b"&Digits=1", signature),
        (URL, body, "A" * 27 + "="),
    ):
        with pytest.raises(ValueError, match="twilio_voice_signature_invalid"):
            project_signed_twilio_voice_call(
                public_url=url,
                raw_body=payload,
                signature=supplied,
                auth_token=AUTH_TOKEN,
                identity_secret=IDENTITY,
            )


@pytest.mark.parametrize("body", [b"", b"A=%ZZ", b"A=1&A=2", b"A=1&", b"A=\x00", b"x" * 8193])
def test_malformed_or_duplicate_form_refused(body):
    with pytest.raises(ValueError, match="twilio_voice_form_invalid"):
        verify_twilio_voice_form(
            public_url=URL, raw_body=body, signature="A" * 27 + "=", auth_token=AUTH_TOKEN
        )


@pytest.mark.parametrize(
    "fields",
    [
        {**FIELDS, "AccountSid": "ACbad"},
        {**FIELDS, "CallSid": "CAbad"},
        {**FIELDS, "From": "anonymous"},
        {**FIELDS, "To": "555-1234"},
        {**FIELDS, "Direction": "outbound-api"},
        {**FIELDS, "CallStatus": "unknown"},
    ],
)
def test_signed_but_unsupported_call_shape_refused(fields):
    with pytest.raises(ValueError, match="twilio_voice_call_shape_invalid"):
        project(fields)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/voice",
        "https://x/voice#frag",
        "https://u:p@x/voice",
        "https://x",
        "https://x:0/voice",
        "https://x:443/voice",
        "https://x:8443/voice",
    ],
)
def test_non_https_or_ambiguous_configured_url_refused(url):
    body, signature = signed()
    with pytest.raises(ValueError, match="twilio_voice_url_invalid"):
        verify_twilio_voice_form(
            public_url=url, raw_body=body, signature=signature, auth_token=AUTH_TOKEN
        )


def test_identity_secret_and_auth_token_are_independent():
    body, signature = signed()
    with pytest.raises(ValueError, match="twilio_voice_auth_token_invalid"):
        project_signed_twilio_voice_call(
            public_url=URL,
            raw_body=body,
            signature=signature,
            auth_token=b"",
            identity_secret=IDENTITY,
        )
    with pytest.raises(ValueError, match="twilio_voice_identity_secret_invalid"):
        project_signed_twilio_voice_call(
            public_url=URL,
            raw_body=body,
            signature=signature,
            auth_token=AUTH_TOKEN,
            identity_secret=b"short",
        )
    with pytest.raises(ValueError, match="twilio_voice_identity_secret_invalid"):
        project_signed_twilio_voice_call(
            public_url=URL,
            raw_body=body,
            signature=signature,
            auth_token=IDENTITY,
            identity_secret=IDENTITY,
        )
