"""Opaque identity for one Core-held WhatsApp App Secret."""

import hmac

_IDENTITY_DOMAIN = b"zelo-whatsapp-app-secret-identity-v1\0"


def whatsapp_app_secret_identity(app_secret: bytes, identity_secret: bytes) -> str:
    if type(app_secret) is not bytes or not 16 <= len(app_secret) <= 512 or not any(app_secret):
        raise ValueError("whatsapp_signature_secret_invalid")
    if (
        type(identity_secret) is not bytes
        or not 32 <= len(identity_secret) <= 512
        or not any(identity_secret)
        or hmac.compare_digest(app_secret, identity_secret)
    ):
        raise ValueError("whatsapp_identity_secret_invalid")
    return hmac.digest(identity_secret, _IDENTITY_DOMAIN + app_secret, "sha256").hex()
