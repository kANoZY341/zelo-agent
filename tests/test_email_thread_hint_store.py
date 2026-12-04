"""Durable email ancestry hints remain untrusted and append-only."""

from contextlib import contextmanager

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import ChannelThreadBindingSpec
from app.database import Database, migration_config
from app.email_thread_hint_store import EmailThreadHintStore
from app.email_thread_hints import UntrustedEmailThreadHints, project_email_thread_hints
from app.models import Conversation, ConversationTurn, EmailThreadHintRecord

SECRET = bytes(range(32))


@contextmanager
def ledger(tmp_path):
    database = Database(tmp_path / "email-hints.sqlite")
    database.migrate()
    try:
        yield database, EmailThreadHintStore(database)
    finally:
        database.close()


def bind(database, *, channel="email", account_key="a" * 64, thread_key="c" * 64):
    with database.transaction() as session:
        conversation = Conversation(title="Email fixture")
        session.add(conversation)
        session.flush()
        conversation_id = conversation.id
    identity = ChannelThreadBindingSpec(
        channel=channel,
        account_key=account_key,
        sender_key="b" * 64,
        thread_key=thread_key,
    )
    ChannelBindingStore(database).bind_thread(
        identity, conversation_id=conversation_id, principal=OperatorPrincipal()
    )
    return identity


def hints(message, *, parent=None, references=None):
    return project_email_thread_hints(
        SECRET, message_id=message, in_reply_to=parent, references=references
    )


def test_email_hints_persist_opaque_ancestry_without_mind_or_delivery(tmp_path):
    with ledger(tmp_path) as (database, store):
        identity = bind(database)
        first = hints("<first@example.com>")
        reply = hints(
            "<reply@example.com>",
            parent="<first@example.com>",
            references="<first@example.com>",
        )
        observed_first, created = store.observe(identity, first, principal=OperatorPrincipal())
        assert created
        observed_reply, created = store.observe(identity, reply, principal=OperatorPrincipal())
        assert created
        assert observed_reply.account_key == identity.account_key
        assert observed_reply.thread_fingerprint == identity.fingerprint()
        assert observed_reply.message_key == reply.message_key
        assert observed_reply.in_reply_to_key == first.message_key
        assert observed_reply.reference_keys == (first.message_key,)
        assert not observed_reply.provider_authenticated
        assert not observed_reply.thread_verified
        assert not observed_reply.mind_admission_authority
        assert not observed_reply.delivery_authority
        assert (
            store.get(identity.account_key, reply.message_key, principal=OperatorPrincipal())
            == observed_reply
        )
        repeated, created = store.observe(identity, reply, principal=OperatorPrincipal())
        assert not created
        assert repeated == observed_reply
        with database.read() as session:
            rows = session.scalars(select(EmailThreadHintRecord)).all()
            assert len(rows) == 2
            assert session.scalar(select(func.count()).select_from(ConversationTurn)) == 0
            assert "first@example.com" not in str(rows[0].__dict__)
            assert "reply@example.com" not in str(rows[1].__dict__)
        assert observed_first.reference_keys == ()


def test_email_hint_replay_conflicts_fail_closed(tmp_path):
    with ledger(tmp_path) as (database, store):
        identity = bind(database)
        message = hints("<reply@example.com>", parent="<first@example.com>")
        store.observe(identity, message, principal=OperatorPrincipal())
        changed = hints("<reply@example.com>", parent="<other@example.com>")
        with pytest.raises(ValueError, match="email_thread_hint_replay_conflict"):
            store.observe(identity, changed, principal=OperatorPrincipal())
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 1


def test_email_hint_identity_is_scoped_to_the_selected_account(tmp_path):
    with ledger(tmp_path) as (database, store):
        first = bind(database)
        second = bind(database, account_key="e" * 64, thread_key="d" * 64)
        candidate = hints("<first@example.com>")
        first_observation, _ = store.observe(first, candidate, principal=OperatorPrincipal())
        second_observation, created = store.observe(
            second, candidate, principal=OperatorPrincipal()
        )
        assert created
        assert first_observation.account_key != second_observation.account_key
        assert first_observation.message_key == second_observation.message_key
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 2


def test_email_hint_requires_bound_email_thread_and_operator(tmp_path):
    with ledger(tmp_path) as (database, store):
        candidate = hints("<first@example.com>")
        unbound = ChannelThreadBindingSpec(
            channel="email", account_key="a" * 64, sender_key="b" * 64, thread_key="c" * 64
        )
        with pytest.raises(ValueError, match="email_thread_unbound"):
            store.observe(unbound, candidate, principal=OperatorPrincipal())
        wrong_channel = bind(database, channel="whatsapp")
        with pytest.raises(ValueError, match="email_thread_required"):
            store.observe(wrong_channel, candidate, principal=OperatorPrincipal())
        identity = bind(database, thread_key="d" * 64)
        with pytest.raises(PermissionError, match="channel_operator_required"):
            store.observe(identity, candidate, principal="ahmad")
        with pytest.raises(PermissionError, match="channel_operator_required"):
            store.get(identity.account_key, candidate.message_key, principal=None)


def test_email_hint_rejects_forged_authority_and_cross_thread_message_replay(tmp_path):
    with ledger(tmp_path) as (database, store):
        identity = bind(database)
        other = bind(database, thread_key="d" * 64)
        candidate = hints("<first@example.com>")
        forged = UntrustedEmailThreadHints(
            message_key=candidate.message_key,
            in_reply_to_key=None,
            reference_keys=(),
            provider_authenticated=True,
        )
        with pytest.raises(ValueError, match="email_thread_hint_invalid"):
            store.observe(identity, forged, principal=OperatorPrincipal())
        store.observe(identity, candidate, principal=OperatorPrincipal())
        with pytest.raises(ValueError, match="email_thread_hint_replay_conflict"):
            store.observe(other, candidate, principal=OperatorPrincipal())


def test_email_hint_table_refuses_update_delete_and_replace(tmp_path):
    with ledger(tmp_path) as (database, store):
        identity = bind(database)
        candidate = hints("<first@example.com>")
        store.observe(identity, candidate, principal=OperatorPrincipal())
        for sql in (
            "UPDATE email_thread_hints SET thread_verified=1",
            "DELETE FROM email_thread_hints",
            "INSERT OR REPLACE INTO email_thread_hints "
            "SELECT * FROM email_thread_hints WHERE message_key=:message_key",
        ):
            with pytest.raises(IntegrityError):
                with database.transaction() as session:
                    session.execute(text(sql), {"message_key": candidate.message_key})
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 1


@pytest.mark.parametrize("references", ['["<alice@example.com>"]', "[42]"])
def test_email_hint_table_refuses_nonopaque_reference_elements(tmp_path, references):
    with ledger(tmp_path) as (database, store):
        identity = bind(database)
        candidate = hints("<first@example.com>")
        store.observe(identity, candidate, principal=OperatorPrincipal())
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(
                    text(
                        "INSERT INTO email_thread_hints "
                        "SELECT account_key, :message_key, thread_fingerprint, NULL, "
                        ":reference_keys, observed_at, operator_id, "
                        "provider_authenticated, thread_verified, "
                        "mind_admission_authority, delivery_authority "
                        "FROM email_thread_hints LIMIT 1"
                    ),
                    {"message_key": "f" * 64, "reference_keys": references},
                )
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 1


def test_existing_channel_binding_survives_email_hint_migration(tmp_path):
    database = Database(tmp_path / "upgrade.sqlite")
    try:
        config = migration_config()
        with database.engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0055_whatsapp_send_response")
        identity = bind(database)
        database.migrate()
        observed, created = EmailThreadHintStore(database).observe(
            identity, hints("<first@example.com>"), principal=OperatorPrincipal()
        )
        assert created
        assert observed.thread_fingerprint == identity.fingerprint()
    finally:
        database.close()
