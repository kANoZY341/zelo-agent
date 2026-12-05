"""Append-only opaque WhatsApp voice-note observation ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0057_whatsapp_voice_notes"
down_revision = "0056_email_thread_hints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = [
        sa.Column("account_key", sa.String(64), primary_key=True),
        sa.Column("message_key", sa.String(64), primary_key=True),
        sa.Column("message_fingerprint", sa.String(64), nullable=False),
        sa.Column(
            "thread_fingerprint",
            sa.String(64),
            sa.ForeignKey("channel_thread_bindings.thread_fingerprint"),
            nullable=False,
        ),
        sa.Column("media_key", sa.String(64), nullable=False),
        sa.Column("media_digest", sa.String(64), nullable=False),
        sa.Column("transcript_digest", sa.String(64), nullable=False),
        sa.Column("provider_received_at", sa.DateTime(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("app_secret_identity", sa.String(64), nullable=False),
        sa.Column("operator_id", sa.String(32), nullable=False),
        sa.Column("provider_authenticated", sa.Boolean(), nullable=False),
        sa.Column("mind_admission_authority", sa.Boolean(), nullable=False),
        sa.Column("delivery_authority", sa.Boolean(), nullable=False),
    ]
    opaque = (
        "account_key",
        "message_key",
        "message_fingerprint",
        "media_key",
        "media_digest",
        "transcript_digest",
        "app_secret_identity",
    )
    checks = [
        sa.CheckConstraint(
            f"length({name}) = 64 AND {name} NOT GLOB '*[^0-9a-f]*'",
            name=f"ck_voice_observation_{name}",
        )
        for name in opaque
    ]
    checks.extend(
        (
            sa.CheckConstraint("operator_id = 'ahmad'", name="ck_voice_observation_operator"),
            sa.CheckConstraint("provider_authenticated = 0", name="ck_voice_observation_provider"),
            sa.CheckConstraint("mind_admission_authority = 0", name="ck_voice_observation_mind"),
            sa.CheckConstraint("delivery_authority = 0", name="ck_voice_observation_delivery"),
            sa.UniqueConstraint("message_fingerprint", name="uq_voice_observation_fingerprint"),
        )
    )
    op.create_table("whatsapp_voice_note_observations", *columns, *checks, sqlite_with_rowid=False)
    op.create_index(
        "ix_whatsapp_voice_note_observations_thread_fingerprint",
        "whatsapp_voice_note_observations",
        ["thread_fingerprint"],
    )
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER whatsapp_voice_note_observations_no_{operation.lower()} "
            f"BEFORE {operation} ON whatsapp_voice_note_observations "
            "BEGIN SELECT RAISE(ABORT, 'whatsapp_voice_note_observations is append-only'); END"
        )
    op.execute(
        "CREATE TRIGGER whatsapp_voice_note_observations_no_duplicate_insert "
        "BEFORE INSERT ON whatsapp_voice_note_observations "
        "WHEN EXISTS (SELECT 1 FROM whatsapp_voice_note_observations "
        "WHERE account_key=NEW.account_key AND message_key=NEW.message_key) "
        "BEGIN SELECT RAISE(ABORT, 'whatsapp_voice_note_observations is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER whatsapp_voice_note_observations_bound_account "
        "BEFORE INSERT ON whatsapp_voice_note_observations "
        "WHEN NOT EXISTS (SELECT 1 FROM channel_thread_bindings "
        "WHERE thread_fingerprint=NEW.thread_fingerprint "
        "AND channel='whatsapp' AND account_key=NEW.account_key) "
        "BEGIN SELECT RAISE(ABORT, 'voice note thread/account mismatch'); END"
    )
    op.execute(
        "CREATE TRIGGER whatsapp_voice_note_observations_no_text_insert "
        "BEFORE INSERT ON whatsapp_voice_note_observations "
        "WHEN EXISTS (SELECT 1 FROM channel_ingress_observations AS message "
        "JOIN channel_thread_bindings AS binding "
        "ON binding.thread_fingerprint=message.thread_fingerprint "
        "WHERE binding.account_key=NEW.account_key AND message.message_key=NEW.message_key) "
        "OR EXISTS (SELECT 1 FROM whatsapp_verified_ingress AS message "
        "JOIN channel_thread_bindings AS binding "
        "ON binding.thread_fingerprint=message.thread_fingerprint "
        "WHERE binding.account_key=NEW.account_key AND message.message_key=NEW.message_key) "
        "BEGIN SELECT RAISE(ABORT, 'voice note message already used by text'); END"
    )
    for table in ("channel_ingress_observations", "whatsapp_verified_ingress"):
        op.execute(
            f"CREATE TRIGGER {table}_no_voice_note_insert "
            f"BEFORE INSERT ON {table} "
            "WHEN EXISTS (SELECT 1 FROM whatsapp_voice_note_observations AS voice "
            "JOIN channel_thread_bindings AS binding "
            "ON binding.thread_fingerprint=NEW.thread_fingerprint "
            "WHERE voice.account_key=binding.account_key AND voice.message_key=NEW.message_key) "
            "BEGIN SELECT RAISE(ABORT, 'text message already used by voice note'); END"
        )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
