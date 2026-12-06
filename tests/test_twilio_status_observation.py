"""Signed call progress remains append-only evidence under a selected account."""

import base64
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from alembic import command
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.database import Database, migration_config
from app.models import TwilioCallStatusObservationRecord
from app.twilio_operator_accounts import TwilioOperatorAccountStore, twilio_auth_token_identity
from app.twilio_status_observation import TwilioStatusObservation
from app.twilio_voice_shape import derive_twilio_account_number_keys

URL = "https://example.com/zelo/call-status"
TOKEN = b"offline-test-token"
IDENTITY = b"i" * 32
ACCOUNT = "AC" + "a" * 32
CALLED = "+18005551212"
OPERATOR = OperatorPrincipal()
NOW = datetime(2026, 12, 6, 12, 1, tzinfo=UTC)
FIELDS = {
    "AccountSid": ACCOUNT,
    "CallSid": "CA" + "b" * 32,
    "From": "+14158675310",
    "To": CALLED,
    "Direction": "inbound",
    "CallStatus": "ringing",
    "CallbackSource": "call-progress-events",
    "SequenceNumber": "0",
    "Timestamp": "Sun, 06 Dec 2026 12:00:00 +0000",
}


def signed(fields=FIELDS):
    body = urlencode(fields).encode("ascii")
    material = URL + "".join(name + fields[name] for name in sorted(fields))
    signature = base64.b64encode(hmac.new(TOKEN, material.encode(), hashlib.sha1).digest())
    return body, signature.decode("ascii")


def selected(database, *, called=CALLED, token=TOKEN):
    account_key, called_key = derive_twilio_account_number_keys(
        account_sid=ACCOUNT, called_number=called, identity_secret=IDENTITY
    )
    TwilioOperatorAccountStore(database).select(
        account_key=account_key,
        called_key=called_key,
        auth_token_identity=twilio_auth_token_identity(token, IDENTITY),
        principal=OPERATOR,
    )
    return account_key


def observer(database, *, token=TOKEN, now=NOW):
    return TwilioStatusObservation(
        database,
        auth_token=token,
        identity_secret=IDENTITY,
        clock=lambda: now,
    )


def observe(service, fields=FIELDS):
    body, signature = signed(fields)
    return service.observe(body, signature, public_url=URL, principal=OPERATOR)


def test_exact_replay_out_of_order_and_no_call_authority(database):
    account_key = selected(database)
    service = observer(database)
    later = {**FIELDS, "SequenceNumber": "2", "CallStatus": "completed"}
    first, created = observe(service, later)
    assert created and first.sequence_number == 2 and first.status == "completed"
    assert not first.provider_authenticated and not first.call_state_authority
    again, created = observe(service, later)
    assert not created and again == first
    earlier, created = observe(service, {**FIELDS, "SequenceNumber": "1"})
    assert created and earlier.sequence_number == 1
    assert earlier.call_key == first.call_key
    assert service.get(account_key, first.call_key, 2, principal=OPERATOR) == first
    assert service.get(account_key, first.call_key, 0, principal=OPERATOR) is None
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(TwilioCallStatusObservationRecord)) == 2
        )


def test_same_sequence_with_changed_signed_claim_refused(database):
    selected(database)
    service = observer(database)
    observe(service)
    with pytest.raises(ValueError, match="twilio_status_replay_conflict"):
        observe(service, {**FIELDS, "CallStatus": "in-progress"})


def test_account_number_token_and_revocation_gate(database):
    service = observer(database)
    with pytest.raises(PermissionError, match="twilio_account_not_selected"):
        observe(service)
    account_key = selected(database, called="+18005550000")
    with pytest.raises(PermissionError, match="twilio_called_number_mismatch"):
        observe(service)
    TwilioOperatorAccountStore(database).revoke(account_key=account_key, principal=OPERATOR)
    with pytest.raises(PermissionError, match="twilio_account_revoked"):
        observe(service)


def test_wrong_trusted_token_identity_refused(database):
    selected(database, token=b"another-token")
    with pytest.raises(PermissionError, match="twilio_auth_token_mismatch"):
        observe(observer(database))


def test_timestamp_freshness_and_operator_refusals(database):
    selected(database)
    with pytest.raises(ValueError, match="twilio_status_freshness_invalid"):
        observe(observer(database, now=NOW + timedelta(days=8)))
    with pytest.raises(ValueError, match="twilio_status_freshness_invalid"):
        observe(observer(database, now=NOW - timedelta(minutes=7)))
    body, signature = signed()
    with pytest.raises(PermissionError, match="twilio_account_operator_required"):
        observer(database).observe(body, signature, public_url=URL, principal=None)
    with pytest.raises(ValueError, match="twilio_status_clock_invalid"):
        observe(observer(database, now=datetime(2026, 12, 6, 12, 1)))


def test_database_rejects_mutation_replacement_and_bad_authority(database):
    selected(database)
    service = observer(database)
    observed, _ = observe(service)
    for statement in (
        "UPDATE twilio_call_status_observations SET call_state_authority=1",
        "DELETE FROM twilio_call_status_observations",
        "INSERT OR REPLACE INTO twilio_call_status_observations "
        "SELECT * FROM twilio_call_status_observations",
    ):
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(text(statement))
    assert service.get(observed.account_key, observed.call_key, 0, principal=OPERATOR) == observed


def test_database_trigger_checks_current_selection(database):
    account_key = selected(database)
    service = observer(database)
    observed, _ = observe(service)
    TwilioOperatorAccountStore(database).revoke(account_key=account_key, principal=OPERATOR)
    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            session.execute(
                text(
                    "INSERT INTO twilio_call_status_observations "
                    "(account_key,call_key,sequence_number,called_key,auth_token_identity,"
                    "event_key,status,provider_timestamp,observed_at,provider_authenticated,"
                    "call_state_authority) "
                    "SELECT account_key,call_key,1,called_key,auth_token_identity,event_key,"
                    "status,provider_timestamp,observed_at,0,0 "
                    "FROM twilio_call_status_observations WHERE sequence_number=0"
                )
            )
    assert service.get(account_key, observed.call_key, 1, principal=OPERATOR) is None


def test_upgrade_from_phone_selection_preserves_choice(settings):
    database = Database(settings.database_path)
    try:
        with database.engine.connect() as connection:
            config = migration_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0060_twilio_account_selection")
        account_key = selected(database)
        database.migrate()
        database.check_schema()
        assert (
            TwilioOperatorAccountStore(database)
            .get(account_key, principal=OPERATOR)
            .currently_selected
        )
        with database.read() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == (
                "0061_twilio_status_observations"
            )
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
        assert "twilio_call_status_observations" in inspect(database.engine).get_table_names()
    finally:
        database.close()
