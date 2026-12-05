"""Offline voice-note replay ledger; no provider download or Mind admission."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import (
    CHANNEL_TEXT_BYTES,
    ChannelThreadBindingSpec,
    channel_message_fingerprint,
    derive_opaque_channel_key,
)
from app.channel_operator_accounts import ChannelOperatorAccountStore
from app.models import (
    ChannelIngressObservationRecord,
    ChannelOperatorAccountRevocationRecord,
    ChannelOperatorAccountSelectionRecord,
    ChannelThreadBindingRecord,
    VerifiedWhatsAppIngressRecord,
    WhatsAppVoiceNoteObservationRecord,
)
from app.storage import SessionStore
from app.whatsapp_app_secret_identity import whatsapp_app_secret_identity
from app.whatsapp_voice_note_events import extract_signed_whatsapp_voice_note_event
from app.whatsapp_voice_note_media import (
    DigestMatchedVoiceNoteMedia,
    match_whatsapp_voice_note_media,
)
from app.whatsapp_voice_note_transcription import UntrustedVoiceNoteTranscript

_MAX_AGE = timedelta(hours=24)
_MAX_FUTURE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class ObservedWhatsAppVoiceNote:
    account_key: str
    message_key: str
    message_fingerprint: str
    thread_fingerprint: str
    media_key: str
    media_digest: str
    transcript_digest: str
    provider_received_at: datetime
    observed_at: datetime
    provider_authenticated: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


@dataclass(frozen=True, slots=True)
class WhatsAppVoiceNoteObservation:
    """Recheck signed claims and current operator choices at each ledger write."""

    database: SessionStore = field(repr=False)
    app_secret: bytes = field(kw_only=True, repr=False)
    identity_secret: bytes = field(kw_only=True, repr=False)
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), kw_only=True, repr=False
    )
    app_secret_identity: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "app_secret_identity",
            whatsapp_app_secret_identity(self.app_secret, self.identity_secret),
        )

    def _key(self, purpose: str, raw: str) -> str:
        return derive_opaque_channel_key(
            self.identity_secret, channel="whatsapp", purpose=purpose, raw_identifier=raw
        )

    def _digest(self, domain: bytes, content: bytes) -> str:
        return hmac.digest(self.identity_secret, domain + b"\0" + content, "sha256").hex()

    @staticmethod
    def _snapshot(row: WhatsAppVoiceNoteObservationRecord) -> ObservedWhatsAppVoiceNote:
        if (
            row.message_fingerprint
            != channel_message_fingerprint(row.thread_fingerprint, row.message_key)
            or row.operator_id != "ahmad"
            or row.provider_authenticated
            or row.mind_admission_authority
            or row.delivery_authority
        ):
            raise ValueError("whatsapp_voice_note_observation_invalid")
        return ObservedWhatsAppVoiceNote(
            account_key=row.account_key,
            message_key=row.message_key,
            message_fingerprint=row.message_fingerprint,
            thread_fingerprint=row.thread_fingerprint,
            media_key=row.media_key,
            media_digest=row.media_digest,
            transcript_digest=row.transcript_digest,
            provider_received_at=row.provider_received_at,
            observed_at=row.observed_at,
        )

    def observe(
        self,
        raw_body: bytes,
        signature_header: str,
        media: DigestMatchedVoiceNoteMedia,
        transcript: UntrustedVoiceNoteTranscript,
        *,
        principal: OperatorPrincipal,
    ) -> tuple[ObservedWhatsAppVoiceNote, bool] | None:
        if type(principal) is not OperatorPrincipal or principal.subject != "ahmad":
            raise PermissionError("channel_operator_required")
        event = extract_signed_whatsapp_voice_note_event(
            raw_body, signature_header, app_secret=self.app_secret
        )
        if event is None:
            return None
        if (
            type(media) is not DigestMatchedVoiceNoteMedia
            or media.provider_account_approved is not False
            or media.media_decode_authority is not False
            or media.mind_admission_authority is not False
            or media.mime_type != "audio/ogg; codecs=opus"
        ):
            raise ValueError("whatsapp_voice_note_media_invalid")
        match_whatsapp_voice_note_media(event, media.audio, content_type=media.mime_type)
        if (
            type(transcript) is not UntrustedVoiceNoteTranscript
            or transcript.provider_account_approved is not False
            or transcript.thread_bound is not False
            or transcript.mind_admission_authority is not False
            or transcript.task_authority is not False
            or type(transcript.text) is not str
            or not transcript.text
            or len(transcript.text) > CHANNEL_TEXT_BYTES
            or transcript.text != transcript.text.strip()
            or "\x00" in transcript.text
        ):
            raise ValueError("whatsapp_voice_note_transcript_invalid")
        try:
            encoded_text = transcript.text.encode("utf-8")
        except UnicodeError:
            raise ValueError("whatsapp_voice_note_transcript_invalid") from None
        if len(encoded_text) > CHANNEL_TEXT_BYTES:
            raise ValueError("whatsapp_voice_note_transcript_invalid")

        now = self.clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("whatsapp_clock_invalid")
        age = now - event.provider_timestamp
        if age < -_MAX_FUTURE or age > _MAX_AGE:
            raise ValueError("whatsapp_voice_note_freshness_invalid")

        provider_account = f"{event.waba_id}:{event.phone_number_id}"
        account_key = self._key("account", provider_account)
        message_key = self._key("message", event.message_id)
        identity = ChannelThreadBindingSpec(
            channel="whatsapp",
            account_key=account_key,
            sender_key=self._key("sender", event.sender_wa_id),
            thread_key=self._key("thread", f"{provider_account}:{event.sender_wa_id}"),
        )
        thread_fingerprint = identity.fingerprint()
        fingerprint = channel_message_fingerprint(thread_fingerprint, message_key)
        media_key = self._key("message", f"media:{event.media_id}")
        media_digest = self._digest(b"zelo-voice-media-v1", event.media_sha256)
        transcript_digest = self._digest(b"zelo-voice-transcript-v1", encoded_text)

        with self.database.transaction() as session:
            selection = session.get(ChannelOperatorAccountSelectionRecord, account_key)
            if selection is None:
                raise PermissionError("whatsapp_account_not_selected")
            revoked = session.get(ChannelOperatorAccountRevocationRecord, account_key)
            selected = ChannelOperatorAccountStore._snapshot(selection, revoked=revoked is not None)
            if not selected.currently_selected:
                raise PermissionError("whatsapp_account_revoked")
            if not hmac.compare_digest(selected.app_secret_identity, self.app_secret_identity):
                raise PermissionError("whatsapp_account_secret_mismatch")
            binding = session.get(ChannelThreadBindingRecord, thread_fingerprint)
            if binding is None:
                raise PermissionError("whatsapp_thread_unbound")
            ChannelBindingStore._verified_binding(binding)
            if (
                binding.channel != "whatsapp"
                or binding.account_key != account_key
                or binding.sender_key != identity.sender_key
                or binding.thread_key != identity.thread_key
            ):
                raise PermissionError("whatsapp_thread_identity_invalid")

            # The message ID is scoped to the selected receiving account even
            # if a replay claims a different sender/thread or payload kind.
            existing = session.get(WhatsAppVoiceNoteObservationRecord, (account_key, message_key))
            if (
                session.scalar(
                    select(ChannelIngressObservationRecord.message_fingerprint)
                    .join(ChannelThreadBindingRecord)
                    .where(
                        ChannelThreadBindingRecord.account_key == account_key,
                        ChannelIngressObservationRecord.message_key == message_key,
                    )
                    .limit(1)
                )
                is not None
                or session.scalar(
                    select(VerifiedWhatsAppIngressRecord.message_fingerprint)
                    .join(ChannelThreadBindingRecord)
                    .where(
                        ChannelThreadBindingRecord.account_key == account_key,
                        VerifiedWhatsAppIngressRecord.message_key == message_key,
                    )
                    .limit(1)
                )
                is not None
            ):
                raise ValueError("whatsapp_voice_note_text_message_conflict")
            if existing is not None:
                saved = self._snapshot(existing)
                if (
                    saved.thread_fingerprint != thread_fingerprint
                    or saved.message_fingerprint != fingerprint
                    or saved.media_key != media_key
                    or saved.media_digest != media_digest
                    or saved.transcript_digest != transcript_digest
                    or saved.provider_received_at != event.provider_timestamp
                    or existing.app_secret_identity != self.app_secret_identity
                ):
                    raise ValueError("whatsapp_voice_note_replay_conflict")
                return saved, False
            row = WhatsAppVoiceNoteObservationRecord(
                account_key=account_key,
                message_key=message_key,
                message_fingerprint=fingerprint,
                thread_fingerprint=thread_fingerprint,
                media_key=media_key,
                media_digest=media_digest,
                transcript_digest=transcript_digest,
                provider_received_at=event.provider_timestamp,
                observed_at=now,
                app_secret_identity=self.app_secret_identity,
                operator_id=principal.subject,
                provider_authenticated=False,
                mind_admission_authority=False,
                delivery_authority=False,
            )
            session.add(row)
            session.flush()
            return self._snapshot(row), True
