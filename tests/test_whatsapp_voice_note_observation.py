"""Signed voice-note replay evidence stays private and outside Mind."""

import base64
import dataclasses
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import ChannelTextIngress, ChannelThreadBindingSpec
from app.channel_operator_accounts import ChannelOperatorAccountStore
from app.database import Database
from app.models import (
    ChannelIngressObservationRecord,
    Conversation,
    ConversationTurn,
    WhatsAppVoiceNoteObservationRecord,
)
from app.whatsapp_app_secret_identity import whatsapp_app_secret_identity
from app.whatsapp_voice_note_events import extract_signed_whatsapp_voice_note_event
from app.whatsapp_voice_note_media import match_whatsapp_voice_note_media
from app.whatsapp_voice_note_observation import WhatsAppVoiceNoteObservation
from app.whatsapp_voice_note_transcription import UntrustedVoiceNoteTranscript

APP_SECRET = bytes(range(32))
IDENTITY_SECRET = bytes(range(64, 96))
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
AUDIO = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()
OPERATOR = OperatorPrincipal()


def signed_event(*, message_id="wamid.HBgLNTQ5MTExAA==", timestamp=NOW):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789012",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": "987654321"},
                            "messages": [
                                {
                                    "from": "15550001111",
                                    "id": message_id,
                                    "timestamp": str(int(timestamp.timestamp())),
                                    "type": "audio",
                                    "audio": {
                                        "id": "123456789012345",
                                        "mime_type": "audio/ogg; codecs=opus",
                                        "sha256": base64.b64encode(
                                            hashlib.sha256(AUDIO).digest()
                                        ).decode(),
                                        "voice": True,
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.new(APP_SECRET, raw, hashlib.sha256).hexdigest()
    event = extract_signed_whatsapp_voice_note_event(raw, signature, app_secret=APP_SECRET)
    media = match_whatsapp_voice_note_media(event, AUDIO, content_type="audio/ogg")
    return raw, signature, media


def configured(tmp_path, *, selected=True, bound=True):
    database = Database(tmp_path / "voice-observation.sqlite")
    database.migrate()
    store = WhatsAppVoiceNoteObservation(
        database, app_secret=APP_SECRET, identity_secret=IDENTITY_SECRET, clock=lambda: NOW
    )
    raw, signature, media = signed_event()
    event = extract_signed_whatsapp_voice_note_event(raw, signature, app_secret=APP_SECRET)
    account = store._key("account", f"{event.waba_id}:{event.phone_number_id}")
    identity = ChannelThreadBindingSpec(
        channel="whatsapp",
        account_key=account,
        sender_key=store._key("sender", event.sender_wa_id),
        thread_key=store._key(
            "thread", f"{event.waba_id}:{event.phone_number_id}:{event.sender_wa_id}"
        ),
    )
    if selected:
        ChannelOperatorAccountStore(database).select(
            account_key=account,
            app_secret_identity=whatsapp_app_secret_identity(APP_SECRET, IDENTITY_SECRET),
            principal=OPERATOR,
        )
    if bound:
        with database.transaction() as session:
            conversation = Conversation(title="Voice fixture")
            session.add(conversation)
            session.flush()
            conversation_id = conversation.id
        ChannelBindingStore(database).bind_thread(
            identity, conversation_id=conversation_id, principal=OPERATOR
        )
    return database, store, identity, raw, signature, media


def test_voice_note_observation_is_opaque_idempotent_and_inert(tmp_path):
    database, store, identity, raw, signature, media = configured(tmp_path)
    try:
        transcript = UntrustedVoiceNoteTranscript("Confidential short speech")
        first, created = store.observe(raw, signature, media, transcript, principal=OPERATOR)
        assert created
        repeated, created = store.observe(raw, signature, media, transcript, principal=OPERATOR)
        assert not created and repeated == first
        assert first.thread_fingerprint == identity.fingerprint()
        assert not first.provider_authenticated
        assert not first.mind_admission_authority
        with database.read() as session:
            assert (
                session.scalar(select(func.count()).select_from(WhatsAppVoiceNoteObservationRecord))
                == 1
            )
            assert session.scalar(select(func.count()).select_from(ConversationTurn)) == 0
            row = session.get(
                WhatsAppVoiceNoteObservationRecord, (first.account_key, first.message_key)
            )
            dump = str(row.__dict__)
            for secret in (
                "Confidential short speech",
                "wamid.HBgLNTQ5MTExAA==",
                "123456789012345",
            ):
                assert secret not in dump
        with pytest.raises(ValueError, match="whatsapp_voice_note_replay_conflict"):
            store.observe(
                raw,
                signature,
                media,
                UntrustedVoiceNoteTranscript("Changed speech"),
                principal=OPERATOR,
            )
        with pytest.raises(ValueError, match="whatsapp_voice_note_replay_conflict"):
            changed_raw, changed_sig, _ = signed_event(timestamp=NOW - timedelta(seconds=1))
            store.observe(changed_raw, changed_sig, media, transcript, principal=OPERATOR)
    finally:
        database.close()


@pytest.mark.parametrize(
    ("selected", "bound", "error"),
    [
        (False, True, "whatsapp_account_not_selected"),
        (True, False, "whatsapp_thread_unbound"),
    ],
)
def test_voice_note_requires_current_selection_and_thread(tmp_path, selected, bound, error):
    database, store, _, raw, signature, media = configured(tmp_path, selected=selected, bound=bound)
    try:
        with pytest.raises(PermissionError, match=error):
            store.observe(
                raw, signature, media, UntrustedVoiceNoteTranscript("Hello"), principal=OPERATOR
            )
    finally:
        database.close()


def test_revocation_and_forged_or_stale_input_refused(tmp_path):
    database, store, identity, raw, signature, media = configured(tmp_path)
    try:
        with pytest.raises(ValueError, match="signature_invalid"):
            store.observe(
                raw + b" ",
                signature,
                media,
                UntrustedVoiceNoteTranscript("Hello"),
                principal=OPERATOR,
            )
        with pytest.raises(ValueError, match="media_invalid"):
            store.observe(
                raw,
                signature,
                dataclasses.replace(media, mind_admission_authority=True),
                UntrustedVoiceNoteTranscript("Hello"),
                principal=OPERATOR,
            )
        with pytest.raises(ValueError, match="transcript_invalid"):
            store.observe(
                raw,
                signature,
                media,
                dataclasses.replace(UntrustedVoiceNoteTranscript("Hello"), thread_bound=True),
                principal=OPERATOR,
            )
        with pytest.raises(ValueError, match="transcript_invalid"):
            store.observe(
                raw,
                signature,
                media,
                UntrustedVoiceNoteTranscript("x" * 1_000_000),
                principal=OPERATOR,
            )
        stale_raw, stale_sig, _ = signed_event(timestamp=NOW - timedelta(hours=25))
        with pytest.raises(ValueError, match="freshness_invalid"):
            store.observe(
                stale_raw,
                stale_sig,
                media,
                UntrustedVoiceNoteTranscript("Hello"),
                principal=OPERATOR,
            )
        ChannelOperatorAccountStore(database).revoke(
            account_key=identity.account_key, principal=OPERATOR
        )
        with pytest.raises(PermissionError, match="whatsapp_account_revoked"):
            store.observe(
                raw, signature, media, UntrustedVoiceNoteTranscript("Hello"), principal=OPERATOR
            )
    finally:
        database.close()


def test_voice_and_text_observation_cannot_reuse_same_message_id(tmp_path):
    database, store, identity, raw, signature, media = configured(tmp_path)
    try:
        observation, _ = store.observe(
            raw, signature, media, UntrustedVoiceNoteTranscript("Hello"), principal=OPERATOR
        )
        ingress = ChannelTextIngress(
            channel="whatsapp",
            account_key=identity.account_key,
            sender_key=identity.sender_key,
            thread_key=identity.thread_key,
            message_key=observation.message_key,
            text="Hello",
            text_sha256=hashlib.sha256(b"Hello").hexdigest(),
            provider_received_at=NOW,
        )
        with pytest.raises(ValueError, match="channel_voice_note_message_conflict"):
            ChannelBindingStore(database).observe_unverified(ingress, principal=OPERATOR)
        with pytest.raises(IntegrityError, match="text message already used by voice note"):
            with database.transaction() as session:
                session.add(
                    ChannelIngressObservationRecord(
                        message_fingerprint=ingress.message_fingerprint(),
                        thread_fingerprint=identity.fingerprint(),
                        message_key=ingress.message_key,
                        text_sha256=ingress.text_sha256,
                        provider_received_at=NOW,
                        observed_at=NOW,
                        operator_id="ahmad",
                        state="unverified",
                        mind_executed=False,
                        delivery_authority=False,
                    )
                )
                session.flush()
        with pytest.raises(IntegrityError, match="text message already used by voice note"):
            with database.transaction() as session:
                session.execute(
                    text(
                        "INSERT OR REPLACE INTO whatsapp_verified_ingress "
                        "(message_fingerprint,thread_fingerprint,message_key,text_sha256,"
                        "provider_received_at,admitted_at,app_secret_identity,"
                        "conversation_turn_id) VALUES "
                        "(:fingerprint,:thread,:message,:digest,:timestamp,"
                        ":timestamp,:secret,:turn)"
                    ),
                    {
                        "fingerprint": ingress.message_fingerprint(),
                        "thread": identity.fingerprint(),
                        "message": ingress.message_key,
                        "digest": ingress.text_sha256,
                        "timestamp": NOW,
                        "secret": store.app_secret_identity,
                        "turn": "00000000-0000-0000-0000-000000000000",
                    },
                )
        with pytest.raises(IntegrityError, match="append-only"):
            with database.transaction() as session:
                session.execute(
                    text(
                        "INSERT OR REPLACE INTO whatsapp_voice_note_observations "
                        "SELECT * FROM whatsapp_voice_note_observations"
                    )
                )
        with database.transaction() as session:
            with pytest.raises(IntegrityError):
                session.execute(
                    text("UPDATE whatsapp_voice_note_observations SET delivery_authority=1")
                )
    finally:
        database.close()


def test_text_observation_blocks_voice_even_through_direct_sql(tmp_path):
    database, store, identity, raw, signature, media = configured(tmp_path)
    try:
        event = extract_signed_whatsapp_voice_note_event(raw, signature, app_secret=APP_SECRET)
        message_key = store._key("message", event.message_id)
        ingress = ChannelTextIngress(
            channel="whatsapp",
            account_key=identity.account_key,
            sender_key=identity.sender_key,
            thread_key=identity.thread_key,
            message_key=message_key,
            text="Hello",
            text_sha256=hashlib.sha256(b"Hello").hexdigest(),
            provider_received_at=NOW,
        )
        ChannelBindingStore(database).observe_unverified(ingress, principal=OPERATOR)
        with pytest.raises(ValueError, match="whatsapp_voice_note_text_message_conflict"):
            store.observe(
                raw, signature, media, UntrustedVoiceNoteTranscript("Hello"), principal=OPERATOR
            )
        with pytest.raises(IntegrityError, match="voice note message already used by text"):
            with database.transaction() as session:
                session.add(
                    WhatsAppVoiceNoteObservationRecord(
                        account_key=identity.account_key,
                        message_key=message_key,
                        message_fingerprint=ingress.message_fingerprint(),
                        thread_fingerprint=identity.fingerprint(),
                        media_key="1" * 64,
                        media_digest="2" * 64,
                        transcript_digest="3" * 64,
                        provider_received_at=NOW,
                        observed_at=NOW,
                        app_secret_identity=store.app_secret_identity,
                        operator_id="ahmad",
                        provider_authenticated=False,
                        mind_admission_authority=False,
                        delivery_authority=False,
                    )
                )
                session.flush()
    finally:
        database.close()
