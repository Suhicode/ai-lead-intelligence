"""add_campaign_fields

Revision ID: 002_add_campaign_fields
Revises: 001_followup_automation
Create Date: 2026-02-24

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision = '002_add_campaign_fields'
down_revision = '001_followup_automation'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Use reflection to check if columns already exist (to avoid OperationalError on dev DBs where create_all built them)
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    columns = [col['name'] for col in inspector.get_columns('campaigns')]

    with op.batch_alter_table('campaigns', schema=None) as batch_op:
        if 'target_filters' not in columns:
            batch_op.add_column(sa.Column('target_filters', sa.JSON(), nullable=True))
        if 'email_template' not in columns:
            batch_op.add_column(sa.Column('email_template', sa.Text(), nullable=True))
        if 'followup_rules' not in columns:
            batch_op.add_column(sa.Column('followup_rules', sa.JSON(), nullable=True))
        if 'send_window' not in columns:
            batch_op.add_column(sa.Column('send_window', sa.String(), nullable=True))
        if 'daily_limit' not in columns:
            batch_op.add_column(sa.Column('daily_limit', sa.Integer(), nullable=True))
        if 'ai_prompt_override' not in columns:
            batch_op.add_column(sa.Column('ai_prompt_override', sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('campaigns', schema=None) as batch_op:
        batch_op.drop_column('ai_prompt_override')
        batch_op.drop_column('daily_limit')
        batch_op.drop_column('send_window')
        batch_op.drop_column('followup_rules')
        batch_op.drop_column('email_template')
        batch_op.drop_column('target_filters')
