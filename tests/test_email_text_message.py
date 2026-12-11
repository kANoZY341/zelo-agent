"""Bounded email text extraction remains inert and untrusted."""

from email.message import EmailMessage

import pytest

from app.channel_contracts import derive_opaque_channel_key
from app.email_text_message import MAX_EMAIL_MESSAGE_BYTES, parse_untrusted_email_text
from app.email_thread_hints import project_email_thread_hints

SECRET = bytes(range(32))


def raw_message(body="Hello Zelo", *, extra_headers=b"", content_type=b"text/plain; charset=utf-8"):
    return (
        b"From: Sender <sender@example.com>\r\n"
        b"To: Ahmad <ahmad@example.com>\r\n"
        b"Message-ID: <reply@example.com>\r\n"
        b"In-Reply-To: <first@example.com>\r\n"
        b"References: <first@example.com>\r\n"
        + extra_headers
        + b"MIME-Version: 1.0\r\nContent-Type: "
        + content_type
        + b"\r\n\r\n"
        + body.encode("utf-8")
    )


def test_plain_message_returns_bounded_text_and_opaque_header_hints():
    candidate = parse_untrusted_email_text(raw_message(), account_secret=SECRET)
    expected = project_email_thread_hints(
        SECRET,
        message_id="<reply@example.com>",
        in_reply_to="<first@example.com>",
        references="<first@example.com>",
    )
    assert candidate.text == "Hello Zelo"
    assert candidate.hints == expected
    assert candidate.sender_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="sender", raw_identifier="sender@example.com"
    )
    assert not candidate.provider_authenticated
    assert not candidate.thread_bound
    assert not candidate.mind_admission_authority
    assert not candidate.delivery_authority
    assert "Hello Zelo" not in repr(candidate)
    assert "sender@example.com" not in repr(candidate)


def test_sender_hint_is_scoped_to_account_secret():
    first = parse_untrusted_email_text(raw_message(), account_secret=SECRET)
    second = parse_untrusted_email_text(raw_message(), account_secret=b"x" * 32)
    assert first.sender_key != second.sender_key


def test_quoted_display_name_with_comma_has_one_sender():
    raw = raw_message().replace(b"Sender <sender@example.com>", b'"Doe, Jane" <sender@example.com>')
    candidate = parse_untrusted_email_text(raw, account_secret=SECRET)
    assert (
        candidate.sender_key
        == parse_untrusted_email_text(raw_message(), account_secret=SECRET).sender_key
    )


def test_sender_domain_case_is_canonical_but_local_part_case_is_retained():
    ordinary = parse_untrusted_email_text(raw_message(), account_secret=SECRET)
    upper_domain = parse_untrusted_email_text(
        raw_message().replace(b"sender@example.com", b"sender@EXAMPLE.COM"),
        account_secret=SECRET,
    )
    upper_local = parse_untrusted_email_text(
        raw_message().replace(b"sender@example.com", b"Sender@example.com"),
        account_secret=SECRET,
    )
    assert ordinary.sender_key == upper_domain.sender_key
    assert ordinary.sender_key != upper_local.sender_key


def test_multipart_alternative_selects_the_only_plain_part():
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Message-ID"] = "<reply@example.com>"
    message.set_content("Plain reply\n", charset="utf-8")
    message.add_alternative("<p>HTML reply</p>", subtype="html")
    candidate = parse_untrusted_email_text(message.as_bytes(), account_secret=SECRET)
    assert candidate.text == "Plain reply"


def test_attached_email_text_is_not_selected_as_the_message_body():
    outer = EmailMessage()
    outer["From"] = "sender@example.com"
    outer["Message-ID"] = "<reply@example.com>"
    outer.set_content("Main message")
    attached = EmailMessage()
    attached["Message-ID"] = "<attached@example.com>"
    attached.set_content("Private attachment text")
    outer.add_attachment(attached)
    candidate = parse_untrusted_email_text(outer.as_bytes(), account_secret=SECRET)
    assert candidate.text == "Main message"


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"", "email_text_message_size_invalid"),
        (b"x" * (MAX_EMAIL_MESSAGE_BYTES + 1), "email_text_message_size_invalid"),
        (raw_message() + b"\x00", "email_text_message_size_invalid"),
        (
            raw_message(extra_headers=b"Message-ID: <other@example.com>\r\n"),
            "email_text_headers_invalid",
        ),
        (raw_message(extra_headers=b"From: other@example.com\r\n"), "email_text_sender_invalid"),
        (
            raw_message().replace(b"Sender <sender@example.com>", b"a@example.com, b@example.com"),
            "email_text_sender_invalid",
        ),
        (
            raw_message().replace(b"From: Sender <sender@example.com>\r\n", b""),
            "email_text_sender_invalid",
        ),
        (
            raw_message().replace(b"Sender <sender@example.com>", b"Group: sender@example.com;"),
            "email_text_sender_invalid",
        ),
        (
            raw_message().replace(b"Sender <sender@example.com>", b"sender@example.com, Empty:;"),
            "email_text_sender_invalid",
        ),
        (
            raw_message().replace(b"Sender <sender@example.com>", b"sender@example.com,"),
            "email_text_sender_invalid",
        ),
        (raw_message(content_type=b"text/html"), "email_text_body_unsupported"),
        (raw_message(content_type=b"broken"), "email_text_message_invalid"),
        (raw_message(extra_headers=b"Content-Disposition: ???\r\n"), "email_text_message_invalid"),
        (
            raw_message(
                extra_headers=b"Content-Disposition: inline\r\nContent-Disposition: attachment\r\n"
            ),
            "email_text_message_invalid",
        ),
        (raw_message(extra_headers=b"Content-Type: text/plain\r\n"), "email_text_message_invalid"),
        (
            raw_message(
                extra_headers=(
                    b"Content-Transfer-Encoding: 7bit\r\nContent-Transfer-Encoding: 8bit\r\n"
                )
            ),
            "email_text_message_invalid",
        ),
        (
            raw_message(extra_headers=b"Content-Transfer-Encoding: x-custom\r\n"),
            "email_text_transfer_invalid",
        ),
        (
            raw_message(content_type=b"text/plain; charset=base64_codec"),
            "email_text_charset_invalid",
        ),
        (
            raw_message(content_type=b"text/plain; charset=no_such_charset"),
            "email_text_charset_invalid",
        ),
        (raw_message(body="   "), "email_text_body_invalid"),
        (raw_message(body="x" * 16_385), "email_text_body_invalid"),
    ],
)
def test_invalid_or_ambiguous_messages_are_refused(raw, error):
    with pytest.raises(ValueError, match=error):
        parse_untrusted_email_text(raw, account_secret=SECRET)


def test_invalid_utf8_or_base64_is_refused():
    invalid_utf8 = raw_message().replace(b"Hello Zelo", b"\xff")
    with pytest.raises(ValueError, match="email_text_body_invalid"):
        parse_untrusted_email_text(invalid_utf8, account_secret=SECRET)
    invalid_base64 = raw_message(extra_headers=b"Content-Transfer-Encoding: base64\r\n")
    invalid_base64 = invalid_base64.replace(b"Hello Zelo", b"%%%")
    with pytest.raises(ValueError, match="email_text_message_invalid"):
        parse_untrusted_email_text(invalid_base64, account_secret=SECRET)


@pytest.mark.parametrize("bad_body", ["abc=ZZ", "abc=Q", "abc="])
def test_malformed_quoted_printable_is_refused(bad_body):
    raw = raw_message(
        body=bad_body, extra_headers=b"Content-Transfer-Encoding: quoted-printable\r\n"
    )
    with pytest.raises(ValueError, match="email_text_transfer_invalid"):
        parse_untrusted_email_text(raw, account_secret=SECRET)


def test_valid_quoted_printable_and_base64_are_decoded():
    qp = raw_message(
        body="Hello=20Zelo", extra_headers=b"Content-Transfer-Encoding: quoted-printable\r\n"
    )
    assert parse_untrusted_email_text(qp, account_secret=SECRET).text == "Hello Zelo"
    b64 = raw_message(
        body="SGVsbG8gWmVsbw==", extra_headers=b"Content-Transfer-Encoding: base64\r\n"
    )
    assert parse_untrusted_email_text(b64, account_secret=SECRET).text == "Hello Zelo"


def test_excessive_mime_depth_is_refused():
    raw = b"Message-ID: <reply@example.com>\r\nMIME-Version: 1.0\r\n"
    for depth in range(40):
        raw += f"Content-Type: multipart/mixed; boundary=b{depth}\r\n\r\n--b{depth}\r\n".encode()
    raw += b"Content-Type: text/plain\r\n\r\nHello"
    for depth in reversed(range(40)):
        raw += f"\r\n--b{depth}--\r\n".encode()
    with pytest.raises(ValueError, match="email_text_message_complexity_invalid"):
        parse_untrusted_email_text(raw, account_secret=SECRET)


def test_two_plain_parts_are_ambiguous():
    message = EmailMessage()
    message["From"] = "sender@example.com"
    message["Message-ID"] = "<reply@example.com>"
    message.make_mixed()
    for text in ("first", "second"):
        part = EmailMessage()
        part.set_content(text)
        message.attach(part)
    with pytest.raises(ValueError, match="email_text_body_unsupported"):
        parse_untrusted_email_text(message.as_bytes(), account_secret=SECRET)


def test_sender_controlled_thread_cycle_is_refused():
    raw = raw_message().replace(b"<first@example.com>", b"<reply@example.com>")
    with pytest.raises(ValueError, match="email_thread_cycle_invalid"):
        parse_untrusted_email_text(raw, account_secret=SECRET)
