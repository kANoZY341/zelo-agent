"""Append-only signed WhatsApp status claims, without delivery authority."""

import sqlalchemy as sa
from alembic import op

revision = "0058_whatsapp_status"
down_revision = "0057_whatsapp_voice_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_status_observations",
        sa.Column(
            "intent_fingerprint",
            sa.String(64),
            sa.ForeignKey("whatsapp_send_responses.intent_fingerprint"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(16), primary_key=True),
        sa.Column("account_key", sa.String(64), nullable=False),
        sa.Column("recipient_key", sa.String(64), nullable=False),
        sa.Column("message_key", sa.String(64), nullable=False),
        sa.Column("app_secret_identity", sa.String(64), nullable=False),
        sa.Column("event_digest", sa.String(64), nullable=False),
        sa.Column("provider_received_at", sa.DateTime(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("provider_authenticated", sa.Boolean(), nullable=False),
        sa.Column("delivery_confirmed", sa.Boolean(), nullable=False),
        sa.Column("transport_authority", sa.Boolean(), nullable=False),
        *(
            sa.CheckConstraint(
                f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*'",
                name=f"ck_whatsapp_status_{name}",
            )
            for name in (
                "intent_fingerprint",
                "account_key",
                "recipient_key",
                "message_key",
                "app_secret_identity",
                "event_digest",
            )
        ),
        sa.CheckConstraint(
            "status IN ('sent','delivered','read','failed')", name="ck_whatsapp_status_kind"
        ),
        sa.CheckConstraint("provider_authenticated=0", name="ck_whatsapp_status_provider"),
        sa.CheckConstraint("delivery_confirmed=0", name="ck_whatsapp_status_delivery"),
        sa.CheckConstraint("transport_authority=0", name="ck_whatsapp_status_transport"),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_whatsapp_status_observations_message_key",
        "whatsapp_status_observations",
        ["message_key"],
    )
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER whatsapp_status_observations_no_{operation.lower()} "
            f"BEFORE {operation} ON whatsapp_status_observations "
            "BEGIN SELECT RAISE(ABORT, 'whatsapp_status_observations is append-only'); END"
        )
    op.execute(
        "CREATE TRIGGER whatsapp_status_observations_no_duplicate_insert "
        "BEFORE INSERT ON whatsapp_status_observations "
        "WHEN EXISTS (SELECT 1 FROM whatsapp_status_observations "
        "WHERE intent_fingerprint=NEW.intent_fingerprint AND status=NEW.status) "
        "BEGIN SELECT RAISE(ABORT, 'whatsapp_status_observations is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER whatsapp_status_observations_response_link "
        "BEFORE INSERT ON whatsapp_status_observations "
        "WHEN NOT EXISTS (SELECT 1 FROM whatsapp_send_responses AS response "
        "JOIN whatsapp_reply_intents AS intent "
        "ON intent.intent_fingerprint=response.intent_fingerprint "
        "WHERE response.intent_fingerprint=NEW.intent_fingerprint "
        "AND response.outcome='success_shape' "
        "AND response.response_message_key=NEW.message_key "
        "AND intent.account_key=NEW.account_key "
        "AND intent.recipient_key=NEW.recipient_key) "
        "BEGIN SELECT RAISE(ABORT, 'whatsapp status response link invalid'); END"
    )
    op.execute(
        "CREATE TRIGGER whatsapp_status_observations_active_selection "
        "BEFORE INSERT ON whatsapp_status_observations "
        "WHEN NOT EXISTS (SELECT 1 FROM channel_operator_account_selections AS selection "
        "WHERE selection.account_key=NEW.account_key "
        "AND selection.app_secret_identity=NEW.app_secret_identity "
        "AND NOT EXISTS (SELECT 1 FROM channel_operator_account_revocations AS revocation "
        "WHERE revocation.account_key=NEW.account_key)) "
        "BEGIN SELECT RAISE(ABORT, 'whatsapp status account selection invalid'); END"
    )
    op.execute(
        "CREATE TRIGGER whatsapp_status_observations_no_terminal_conflict "
        "BEFORE INSERT ON whatsapp_status_observations "
        "WHEN (NEW.status='failed' AND EXISTS "
        "(SELECT 1 FROM whatsapp_status_observations WHERE "
        "intent_fingerprint=NEW.intent_fingerprint AND status IN ('delivered','read'))) "
        "OR (NEW.status!='failed' AND EXISTS "
        "(SELECT 1 FROM whatsapp_status_observations WHERE "
        "intent_fingerprint=NEW.intent_fingerprint AND status='failed')) "
        "BEGIN SELECT RAISE(ABORT, 'whatsapp status terminal conflict'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
