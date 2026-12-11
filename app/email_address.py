"""Strict ASCII mailbox address syntax shared by email candidates."""

import re

_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\Z", re.ASCII)


def email_address(value: object) -> str:
    if type(value) is not str or not 3 <= len(value) <= 254 or _ADDRESS.fullmatch(value) is None:
        raise ValueError("email_mailbox_address_invalid")
    local, domain = value.split("@", 1)
    labels = domain.split(".")
    if (
        local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(labels) < 2
        or any(
            not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        )
    ):
        raise ValueError("email_mailbox_address_invalid")
    return f"{local}@{domain.lower()}"
