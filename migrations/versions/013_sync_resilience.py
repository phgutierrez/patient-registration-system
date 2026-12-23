"""Tabelas locais para itens equivalentes e eventos em retentativa.

Revision ID: 013_sync_resilience
Revises: 012_offline_sync
"""
from alembic import op
import sqlalchemy as sa


revision = '013_sync_resilience'
down_revision = '012_offline_sync'
branch_labels = None
depends_on = None


def upgrade():
    # O próprio aplicativo cria estas tabelas quando faltam.
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if 'sync_entity_aliases' not in tables:
        op.create_table(
            'sync_entity_aliases',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('entity_type', sa.String(50), nullable=False),
            sa.Column('alias_uuid', sa.String(36), nullable=False),
            sa.Column('entity_uuid', sa.String(36), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.UniqueConstraint('entity_type', 'alias_uuid', name='uq_sync_entity_alias'),
        )
    if 'sync_retry_events' not in tables:
        op.create_table(
            'sync_retry_events',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('event_uuid', sa.String(36), nullable=False),
            sa.Column('source_device_uuid', sa.String(36), nullable=False),
            sa.Column('source_sequence', sa.Integer(), nullable=False),
            sa.Column('payload_json', sa.Text(), nullable=False),
            sa.Column('reason', sa.String(500), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
        )
        op.create_index('ix_sync_retry_events_event_uuid', 'sync_retry_events', ['event_uuid'], unique=True)


def downgrade():
    op.drop_table('sync_retry_events')
    op.drop_table('sync_entity_aliases')
