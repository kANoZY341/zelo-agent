"""Phone-account choice remains opaque, final on revocation, and inert."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.database import Database, migration_config
from app.models import (
    ConversationTurn,
    TwilioOperatorAccountRevocationRecord,
    TwilioOperatorAccountSelectionRecord,
)
from app.twilio_operator_accounts import TwilioOperatorAccountStore, twilio_auth_token_identity

ACCOUNT = "a" * 64
CALLED = "b" * 64
TOKEN_ID = "c" * 64
OPERATOR = OperatorPrincipal()


def test_token_identity_is_private_and_keyed():
    first = twilio_auth_token_identity(b"offline-token", b"i" * 32)
    assert len(first) == 64
    assert first != twilio_auth_token_identity(b"offline-token", b"j" * 32)
    assert first != twilio_auth_token_identity(b"other-token", b"i" * 32)
    assert "offline-token" not in first
    with pytest.raises(ValueError, match="twilio_voice_identity_secret_invalid"):
        twilio_auth_token_identity(b"i" * 32, b"i" * 32)


def test_selection_conflict_revocation_and_inert_flags(database):
    registry = TwilioOperatorAccountStore(database)
    assert registry.get(ACCOUNT, principal=OPERATOR) is None
    first, created = registry.select(
        account_key=ACCOUNT,
        called_key=CALLED,
        auth_token_identity=TOKEN_ID,
        principal=OPERATOR,
    )
    assert created and first.currently_selected
    again, created = registry.select(
        account_key=ACCOUNT,
        called_key=CALLED,
        auth_token_identity=TOKEN_ID,
        principal=OPERATOR,
    )
    assert not created and again == first
    assert not first.provider_authenticated and not first.call_authority
    for called, token in (("d" * 64, TOKEN_ID), (CALLED, "d" * 64)):
        with pytest.raises(ValueError, match="twilio_account_selection_conflict"):
            registry.select(
                account_key=ACCOUNT,
                called_key=called,
                auth_token_identity=token,
                principal=OPERATOR,
            )
    with database.read() as session:
        assert session.scalar(select(func.count()).select_from(ConversationTurn)) == 0
    assert registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    assert not registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    assert not registry.get(ACCOUNT, principal=OPERATOR).currently_selected
    with pytest.raises(ValueError, match="twilio_account_selection_revoked"):
        registry.select(
            account_key=ACCOUNT,
            called_key=CALLED,
            auth_token_identity=TOKEN_ID,
            principal=OPERATOR,
        )
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(TwilioOperatorAccountSelectionRecord))
            == 1
        )
        assert (
            session.scalar(select(func.count()).select_from(TwilioOperatorAccountRevocationRecord))
            == 1
        )


@pytest.mark.parametrize("bad", [None, "", "0" * 64, "A" * 64, "z" * 64, "a" * 63])
def test_invalid_opaque_keys_refused(database, bad):
    registry = TwilioOperatorAccountStore(database)
    for account, called, token in (
        (bad, CALLED, TOKEN_ID),
        (ACCOUNT, bad, TOKEN_ID),
        (ACCOUNT, CALLED, bad),
    ):
        with pytest.raises(ValueError, match="twilio_account_selection_identity_invalid"):
            registry.select(
                account_key=account,
                called_key=called,
                auth_token_identity=token,
                principal=OPERATOR,
            )


def test_non_operator_and_unknown_revocation_refused(database):
    registry = TwilioOperatorAccountStore(database)
    with pytest.raises(PermissionError, match="twilio_account_operator_required"):
        registry.select(
            account_key=ACCOUNT,
            called_key=CALLED,
            auth_token_identity=TOKEN_ID,
            principal=None,
        )
    with pytest.raises(LookupError, match="twilio_account_not_selected"):
        registry.revoke(account_key=ACCOUNT, principal=OPERATOR)


def test_competing_selections_have_one_winner(database):
    registry = TwilioOperatorAccountStore(database)
    barrier = Barrier(2)

    def choose(called):
        barrier.wait(timeout=10)
        try:
            registry.select(
                account_key=ACCOUNT,
                called_key=called,
                auth_token_identity=TOKEN_ID,
                principal=OPERATOR,
            )
            return "created"
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(choose, CALLED)
        right = pool.submit(choose, "d" * 64)
        assert sorted((left.result(timeout=30), right.result(timeout=30))) == [
            "created",
            "twilio_account_selection_conflict",
        ]


def test_database_refuses_mutation_replacement_and_authority(database):
    registry = TwilioOperatorAccountStore(database)
    registry.select(
        account_key=ACCOUNT,
        called_key=CALLED,
        auth_token_identity=TOKEN_ID,
        principal=OPERATOR,
    )
    registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    for statement in (
        "UPDATE twilio_operator_account_selections SET call_authority=1",
        "DELETE FROM twilio_operator_account_selections",
        "INSERT OR REPLACE INTO twilio_operator_account_selections "
        "SELECT * FROM twilio_operator_account_selections",
        "UPDATE twilio_operator_account_revocations SET operator_id='other'",
        "DELETE FROM twilio_operator_account_revocations",
        "INSERT OR REPLACE INTO twilio_operator_account_revocations "
        "SELECT * FROM twilio_operator_account_revocations",
    ):
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(text(statement))
    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            session.execute(
                text(
                    "INSERT INTO twilio_operator_account_selections "
                    "(account_key,called_key,auth_token_identity,operator_id,selected_at,"
                    "provider_authenticated,call_authority) "
                    "VALUES (:account,:called,:token,'ahmad',CURRENT_TIMESTAMP,0,1)"
                ),
                {"account": "d" * 64, "called": CALLED, "token": TOKEN_ID},
            )


def test_upgrade_from_email_account_head_preserves_selection(settings):
    database = Database(settings.database_path)
    try:
        with database.engine.connect() as connection:
            config = migration_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0059_email_account_selection")
        with database.transaction() as session:
            session.execute(
                text(
                    "INSERT INTO email_operator_account_selections "
                    "(account_key,connector_identity,operator_id,selected_at,"
                    "provider_authenticated,mind_admission_authority,delivery_authority) "
                    "VALUES (:account,:connector,'ahmad',CURRENT_TIMESTAMP,0,0,0)"
                ),
                {"account": ACCOUNT, "connector": CALLED},
            )
        database.migrate()
        database.check_schema()
        with database.read() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == (
                "0061_twilio_status_observations"
            )
            assert (
                session.scalar(text("SELECT COUNT(*) FROM email_operator_account_selections")) == 1
            )
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
        assert "twilio_operator_account_selections" in inspect(database.engine).get_table_names()
    finally:
        database.close()
