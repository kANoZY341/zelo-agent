"""Opaque email mailbox choice and permanent revocation stay non-authoritative."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.email_operator_accounts import EmailOperatorAccountStore
from app.models import (
    ConversationTurn,
    EmailOperatorAccountRevocationRecord,
    EmailOperatorAccountSelectionRecord,
)

ACCOUNT = "a" * 64
CONNECTOR = "b" * 64
OPERATOR = OperatorPrincipal()


def store(database):
    return EmailOperatorAccountStore(database)


def test_selection_idempotence_conflict_and_inert_flags(database):
    registry = store(database)
    first, created = registry.select(
        account_key=ACCOUNT, connector_identity=CONNECTOR, principal=OPERATOR
    )
    assert created and first.currently_selected
    again, created = registry.select(
        account_key=ACCOUNT, connector_identity=CONNECTOR, principal=OPERATOR
    )
    assert not created and again == first
    assert not first.provider_authenticated
    assert not first.mind_admission_authority
    assert not first.delivery_authority
    with pytest.raises(ValueError, match="email_account_selection_conflict"):
        registry.select(account_key=ACCOUNT, connector_identity="c" * 64, principal=OPERATOR)
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(EmailOperatorAccountSelectionRecord))
            == 1
        )
        assert session.scalar(select(func.count()).select_from(ConversationTurn)) == 0


def test_revocation_is_final_and_readable(database):
    registry = store(database)
    assert registry.get(ACCOUNT, principal=OPERATOR) is None
    with pytest.raises(LookupError, match="email_account_not_selected"):
        registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    registry.select(account_key=ACCOUNT, connector_identity=CONNECTOR, principal=OPERATOR)
    assert registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    assert not registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    retained = registry.get(ACCOUNT, principal=OPERATOR)
    assert retained is not None and not retained.currently_selected
    assert not retained.provider_authenticated and not retained.delivery_authority
    with pytest.raises(ValueError, match="email_account_selection_revoked"):
        registry.select(account_key=ACCOUNT, connector_identity=CONNECTOR, principal=OPERATOR)
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(EmailOperatorAccountRevocationRecord))
            == 1
        )


@pytest.mark.parametrize(
    "bad", [None, "", "A" * 64, "g" * 64, "a" * 63, "a" * 65, "0" * 64, b"a" * 64]
)
def test_bad_opaque_keys_refused(database, bad):
    registry = store(database)
    with pytest.raises(ValueError, match="email_account_selection_identity_invalid"):
        registry.select(account_key=bad, connector_identity=CONNECTOR, principal=OPERATOR)
    with pytest.raises(ValueError, match="email_account_selection_identity_invalid"):
        registry.select(account_key=ACCOUNT, connector_identity=bad, principal=OPERATOR)
    with pytest.raises(ValueError, match="email_account_selection_identity_invalid"):
        registry.get(bad, principal=OPERATOR)
    with pytest.raises(ValueError, match="email_account_selection_identity_invalid"):
        registry.revoke(account_key=bad, principal=OPERATOR)


@pytest.mark.parametrize("principal", [None, "ahmad", {"subject": "ahmad"}])
def test_non_operator_refused(database, principal):
    registry = store(database)
    with pytest.raises(PermissionError, match="email_account_operator_required"):
        registry.select(account_key=ACCOUNT, connector_identity=CONNECTOR, principal=principal)
    with pytest.raises(PermissionError, match="email_account_operator_required"):
        registry.get(ACCOUNT, principal=principal)
    with pytest.raises(PermissionError, match="email_account_operator_required"):
        registry.revoke(account_key=ACCOUNT, principal=principal)


def test_competing_selections_have_one_winner(database):
    barrier = Barrier(2)
    registry = store(database)

    def choose(connector_identity):
        barrier.wait(timeout=10)
        try:
            result, created = registry.select(
                account_key=ACCOUNT, connector_identity=connector_identity, principal=OPERATOR
            )
            return ("created" if created else "repeat", result.connector_identity)
        except ValueError as error:
            return ("conflict", str(error))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(choose, CONNECTOR)
        second = pool.submit(choose, "c" * 64)
        outcomes = [first.result(timeout=30), second.result(timeout=30)]
    assert sorted(result[0] for result in outcomes) == ["conflict", "created"]
    assert [value for kind, value in outcomes if kind == "conflict"] == [
        "email_account_selection_conflict"
    ]


def test_database_refuses_mutation_and_replacement(database):
    registry = store(database)
    registry.select(account_key=ACCOUNT, connector_identity=CONNECTOR, principal=OPERATOR)
    registry.revoke(account_key=ACCOUNT, principal=OPERATOR)
    for statement in (
        "UPDATE email_operator_account_selections SET delivery_authority=1",
        "DELETE FROM email_operator_account_selections",
        "INSERT OR REPLACE INTO email_operator_account_selections "
        "SELECT * FROM email_operator_account_selections",
        "UPDATE email_operator_account_revocations SET operator_id='other'",
        "DELETE FROM email_operator_account_revocations",
        "INSERT OR REPLACE INTO email_operator_account_revocations "
        "SELECT * FROM email_operator_account_revocations",
    ):
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(text(statement))
    assert not registry.get(ACCOUNT, principal=OPERATOR).currently_selected


def test_database_refuses_authority_and_invalid_identity(database):
    for account_key, connector_identity, authority in (
        ("0" * 64, CONNECTOR, 0),
        (ACCOUNT, "0" * 64, 0),
        (ACCOUNT, CONNECTOR, 1),
    ):
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(
                    text(
                        "INSERT INTO email_operator_account_selections "
                        "(account_key,connector_identity,operator_id,selected_at,"
                        "provider_authenticated,mind_admission_authority,delivery_authority) "
                        "VALUES (:account,:connector,'ahmad',CURRENT_TIMESTAMP,0,0,:authority)"
                    ),
                    {
                        "account": account_key,
                        "connector": connector_identity,
                        "authority": authority,
                    },
                )
