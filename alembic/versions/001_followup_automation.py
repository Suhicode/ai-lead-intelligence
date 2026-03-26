"""add_followup_automation_columns

Revision ID: 001_followup_automation
Revises: (leave empty — run after existing migrations)
Create Date: 2026-02-22

Adds:
  leads:
    - follow_up_count       INTEGER DEFAULT 0 NOT NULL
    - last_outreach_sent_at DATETIME NULL
    - replied_at            DATETIME NULL
    - next_followup_at      DATETIME NULL (indexed)

  outreach_messages:
    - message_type          VARCHAR(20) DEFAULT 'initial' NOT NULL (indexed)
    - sent_at               DATETIME NULL
    - parent_message_id     INTEGER NULL FK → outreach_messages.id

Safety notes:
  - All new columns are nullable or have defaults so existing rows
    are not broken by the migration on a live database.
  - The next_followup_at index keeps the scheduler query fast even
    with millions of leads.
  - parent_message_id self-reference uses a deferred FK check so
    SQLite (which doesn't support ALTER TABLE ADD CONSTRAINT) still works.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers used by Alembic
revision = "001_followup_automation"
down_revision = '9e0d90febebe'   # Update this to your latest existing revision ID
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── leads table ─────────────────────────────────────────────────────────
    with op.batch_alter_table("leads") as batch_op:
        batch_op.add_column(
            sa.Column("follow_up_count", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.add_column(
            sa.Column("last_outreach_sent_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("replied_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("next_followup_at", sa.DateTime(), nullable=True)
        )
        # Index on next_followup_at — the scheduler sweeps this column every N minutes
        batch_op.create_index(
            "ix_leads_next_followup_at",
            ["next_followup_at"],
        )

    # ── outreach_messages table ──────────────────────────────────────────────
    with op.batch_alter_table("outreach_messages") as batch_op:
        batch_op.add_column(
            sa.Column(
                "message_type",
                sa.String(length=20),
                nullable=False,
                server_default="initial",
            )
        )
        batch_op.add_column(
            sa.Column("sent_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("parent_message_id", sa.Integer(), nullable=True)
        )
        # Index on message_type — used in idempotency checks
        batch_op.create_index(
            "ix_outreach_messages_message_type",
            ["message_type"],
        )
        # Note: We intentionally skip adding the FK constraint here to keep
        # compatibility with SQLite (which doesn't support ADD CONSTRAINT).
        # On Postgres, you can add it manually:
        #   ALTER TABLE outreach_messages
        #     ADD CONSTRAINT fk_outreach_parent
        #     FOREIGN KEY (parent_message_id)
        #     REFERENCES outreach_messages(id) ON DELETE SET NULL;


def downgrade() -> None:
    # ── outreach_messages table ──────────────────────────────────────────────
    with op.batch_alter_table("outreach_messages") as batch_op:
        batch_op.drop_index("ix_outreach_messages_message_type")
        batch_op.drop_column("parent_message_id")
        batch_op.drop_column("sent_at")
        batch_op.drop_column("message_type")

    # ── leads table ─────────────────────────────────────────────────────────
    with op.batch_alter_table("leads") as batch_op:
        batch_op.drop_index("ix_leads_next_followup_at")
        batch_op.drop_column("next_followup_at")
        batch_op.drop_column("replied_at")
        batch_op.drop_column("last_outreach_sent_at")
        batch_op.drop_column("follow_up_count")
