"""Signed status replay evidence remains bound and non-authoritative."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.channel_operator_accounts import ChannelOperatorAccountStore
from app.models import WhatsAppStatusObservationRecord
from app.whatsapp_status_observation import WhatsAppStatusObservation
from tests.test_whatsapp_send_attempt import _arguments
from tests.test_whatsapp_send_response import OUTBOUND_WAMID, _claimed, _observe


def signed_status(
    now,
    *,
    status="sent",
    account="123456789012",
    recipient="15550001111",
    wamid=OUTBOUND_WAMID,
    callback=None,
):
    record = {
        "id": wamid,
        "status": status,
        "timestamp": str(int(now.timestamp())),
        "recipient_id": recipient,
    }
    if status == "failed":
        record["errors"] = [{"code": 131026}]
    if callback is not None:
        record["biz_opaque_callback_data"] = callback
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": account,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": "987654321"},
                            "statuses": [record],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.new(_arguments()["app_secret"], raw, hashlib.sha256).hexdigest()
    return raw, signature


def store(database, now):
    return WhatsAppStatusObservation(
        database,
        app_secret=_arguments()["app_secret"],
        identity_secret=_arguments()["identity_secret"],
        clock=lambda: now,
    )


def test_status_progression_and_exact_replay_are_opaque_and_inert(settings, database):
    intent_fingerprint, _ = _claimed(settings, database)
    response = _observe(database, intent_fingerprint)
    now = datetime.now(UTC)
    ledger = store(database, now)
    sent_raw, sent_sig = signed_status(now, status="sent")
    sent, created = ledger.observe(sent_raw, sent_sig, principal=OperatorPrincipal())
    assert created and sent.current_status == "sent"
    delivered_raw, delivered_sig = signed_status(now + timedelta(seconds=1), status="delivered")
    delivered, created = ledger.observe(delivered_raw, delivered_sig, principal=OperatorPrincipal())
    assert created and delivered.current_status == "delivered"
    repeated, created = ledger.observe(delivered_raw, delivered_sig, principal=OperatorPrincipal())
    assert not created and repeated == delivered
    read_raw, read_sig = signed_status(now + timedelta(seconds=2), status="read")
    read, created = ledger.observe(read_raw, read_sig, principal=OperatorPrincipal())
    assert created and read.current_status == "read"
    assert read.message_key == response.response_message_key
    assert not read.provider_authenticated
    assert not read.delivery_confirmed
    assert not read.transport_authority
    assert ledger.get_current(intent_fingerprint, principal=OperatorPrincipal()) == read
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(WhatsAppStatusObservationRecord)) == 3
        )
        assert OUTBOUND_WAMID not in str(
            session.scalars(select(WhatsAppStatusObservationRecord)).all()
        )


def test_failed_status_is_terminal_after_sent(settings, database):
    intent_fingerprint, _ = _claimed(settings, database)
    _observe(database, intent_fingerprint)
    now = datetime.now(UTC)
    ledger = store(database, now)
    raw, signature = signed_status(now, status="sent")
    ledger.observe(raw, signature, principal=OperatorPrincipal())
    raw, signature = signed_status(now, status="failed")
    failed, created = ledger.observe(raw, signature, principal=OperatorPrincipal())
    assert created and failed.current_status == "failed"
    raw, signature = signed_status(now, status="delivered")
    with pytest.raises(ValueError, match="whatsapp_status_sequence_conflict"):
        ledger.observe(raw, signature, principal=OperatorPrincipal())
    with pytest.raises(IntegrityError, match="terminal conflict"):
        with database.transaction() as session:
            prior = session.get(WhatsAppStatusObservationRecord, (intent_fingerprint, "failed"))
            session.add(
                WhatsAppStatusObservationRecord(
                    intent_fingerprint=intent_fingerprint,
                    status="delivered",
                    account_key=prior.account_key,
                    recipient_key=prior.recipient_key,
                    message_key=prior.message_key,
                    app_secret_identity=prior.app_secret_identity,
                    event_digest=prior.event_digest,
                    provider_received_at=now,
                    observed_at=now,
                    provider_authenticated=False,
                    delivery_confirmed=False,
                    transport_authority=False,
                )
            )
            session.flush()


def test_status_requires_matching_response_and_current_account(settings, database):
    intent_fingerprint, ingress = _claimed(settings, database)
    now = datetime.now(UTC)
    ledger = store(database, now)
    raw, signature = signed_status(now)
    with pytest.raises(PermissionError, match="response_not_bound"):
        ledger.observe(raw, signature, principal=OperatorPrincipal())
    _observe(database, intent_fingerprint)
    with pytest.raises(ValueError, match="signature_invalid"):
        ledger.observe(raw + b" ", signature, principal=OperatorPrincipal())
    for changed in (
        {"account": "123456789013"},
        {"recipient": "15550001112"},
        {"wamid": "wamid.other"},
    ):
        bad_raw, bad_signature = signed_status(now, **changed)
        with pytest.raises((PermissionError, ValueError)):
            ledger.observe(bad_raw, bad_signature, principal=OperatorPrincipal())
    ChannelOperatorAccountStore(database).revoke(
        account_key=ingress.account_key, principal=OperatorPrincipal()
    )
    with pytest.raises(PermissionError, match="account_revoked"):
        ledger.observe(raw, signature, principal=OperatorPrincipal())


def test_changed_repeat_and_stale_claim_are_refused(settings, database):
    intent_fingerprint, _ = _claimed(settings, database)
    _observe(database, intent_fingerprint)
    now = datetime.now(UTC)
    ledger = store(database, now)
    raw, signature = signed_status(now)
    ledger.observe(raw, signature, principal=OperatorPrincipal())
    changed_raw, changed_signature = signed_status(now + timedelta(seconds=10))
    with pytest.raises(ValueError, match="whatsapp_status_replay_conflict"):
        ledger.observe(changed_raw, changed_signature, principal=OperatorPrincipal())
    changed_raw, changed_signature = signed_status(now, callback="changed-optional-field")
    with pytest.raises(ValueError, match="whatsapp_status_replay_conflict"):
        ledger.observe(changed_raw, changed_signature, principal=OperatorPrincipal())
    old_raw, old_signature = signed_status(now - timedelta(days=8))
    with pytest.raises(ValueError, match="whatsapp_status_freshness_invalid"):
        ledger.observe(old_raw, old_signature, principal=OperatorPrincipal())


def test_database_refuses_authority_and_replacement(settings, database):
    intent_fingerprint, _ = _claimed(settings, database)
    _observe(database, intent_fingerprint)
    now = datetime.now(UTC)
    raw, signature = signed_status(now)
    store(database, now).observe(raw, signature, principal=OperatorPrincipal())
    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            session.execute(text("UPDATE whatsapp_status_observations SET delivery_confirmed=1"))
    with pytest.raises(IntegrityError, match="append-only"):
        with database.transaction() as session:
            session.execute(
                text(
                    "INSERT OR REPLACE INTO whatsapp_status_observations "
                    "SELECT * FROM whatsapp_status_observations"
                )
            )
    for message_key, confirmed, error in (
        ("f" * 64, False, "response link invalid"),
        (None, True, "ck_whatsapp_status_delivery"),
    ):
        with pytest.raises(IntegrityError, match=error):
            with database.transaction() as session:
                sent = session.get(WhatsAppStatusObservationRecord, (intent_fingerprint, "sent"))
                session.add(
                    WhatsAppStatusObservationRecord(
                        intent_fingerprint=intent_fingerprint,
                        status="delivered",
                        account_key=sent.account_key,
                        recipient_key=sent.recipient_key,
                        message_key=message_key or sent.message_key,
                        app_secret_identity=sent.app_secret_identity,
                        event_digest=sent.event_digest,
                        provider_received_at=now,
                        observed_at=now,
                        provider_authenticated=False,
                        delivery_confirmed=confirmed,
                        transport_authority=False,
                    )
                )
                session.flush()
