"""Email header hints are opaque candidates, never account or thread proof."""

import pytest

from app.channel_contracts import derive_opaque_channel_key
from app.email_thread_hints import project_email_thread_hints

SECRET = bytes(range(32))
OTHER_SECRET = bytes(range(1, 33))


def test_new_message_yields_only_an_opaque_untrusted_message_key():
    hints = project_email_thread_hints(SECRET, message_id="<first.1@example.com>")
    assert hints.message_key == derive_opaque_channel_key(
        SECRET, channel="email", purpose="message", raw_identifier="<first.1@example.com>"
    )
    assert hints.in_reply_to_key is None
    assert hints.reference_keys == ()
    assert not hints.provider_authenticated
    assert not hints.thread_bound
    assert not hints.mind_admission_authority
    assert not hints.delivery_authority
    assert "first.1@example.com" not in repr(hints)


def test_reply_hints_preserve_order_and_account_secret_scope():
    args = {
        "message_id": "<third@example.com>",
        "in_reply_to": "<second@example.com>",
        "references": "<first@example.com>\t<second@example.com>",
    }
    hints = project_email_thread_hints(SECRET, **args)
    assert hints.in_reply_to_key == hints.reference_keys[-1]
    assert hints.reference_keys[0] == derive_opaque_channel_key(
        SECRET, channel="email", purpose="message", raw_identifier="<first@example.com>"
    )
    other = project_email_thread_hints(OTHER_SECRET, **args)
    assert hints.message_key != other.message_key
    assert hints.reference_keys != other.reference_keys


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"message_id": "first@example.com"}, "email_message_id_invalid"),
        ({"message_id": "<first@example.com>\nBcc: x"}, "email_message_id_invalid"),
        ({"message_id": "<first@exämple.com>"}, "email_message_id_invalid"),
        ({"message_id": "<first..last@example.com>"}, "email_message_id_invalid"),
        ({"message_id": "<first@example..com>"}, "email_message_id_invalid"),
        (
            {
                "message_id": "<second@example.com>",
                "in_reply_to": "<first@example.com> <other@example.com>",
            },
            "email_message_id_invalid",
        ),
        (
            {"message_id": "<second@example.com>", "in_reply_to": "<second@example.com>"},
            "email_thread_cycle_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "references": "<first@example.com> <first@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {"message_id": "<third@example.com>", "references": "<first@example.com> junk"},
            "email_references_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "references": "<first@example.com>\n<second@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "references": "<first@example.com>\u00a0<second@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "references": "<first@example.com>\u0085<second@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "references": "<first@example.com>\u2028<second@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {
                "message_id": "<third@example.com>",
                "in_reply_to": "<second@example.com>",
                "references": "<first@example.com>",
            },
            "email_references_invalid",
        ),
        (
            {"message_id": "<third@example.com>", "references": "<third@example.com>"},
            "email_thread_cycle_invalid",
        ),
    ],
)
def test_malformed_or_inconsistent_thread_hints_fail_closed(kwargs, error):
    with pytest.raises(ValueError, match=error):
        project_email_thread_hints(SECRET, **kwargs)


def test_references_are_bounded():
    references = " ".join(f"<m{index}@example.com>" for index in range(33))
    with pytest.raises(ValueError, match="email_references_invalid"):
        project_email_thread_hints(SECRET, message_id="<last@example.com>", references=references)

    oversized_ascii = "<first@example.com>" + " " * 4097 + "<second@example.com>"
    with pytest.raises(ValueError, match="email_references_invalid"):
        project_email_thread_hints(
            SECRET, message_id="<last@example.com>", references=oversized_ascii
        )

    oversized_utf8 = "<first@example.com>" + "\u00a0" * 3000 + "<second@example.com>"
    assert len(oversized_utf8) < 4096
    assert len(oversized_utf8.encode("utf-8")) > 4096
    with pytest.raises(ValueError, match="email_references_invalid"):
        project_email_thread_hints(
            SECRET, message_id="<last@example.com>", references=oversized_utf8
        )


def test_header_keys_keep_exact_message_id_case():
    upper = project_email_thread_hints(SECRET, message_id="<Case@Example.com>")
    lower = project_email_thread_hints(SECRET, message_id="<case@example.com>")
    assert upper.message_key != lower.message_key
