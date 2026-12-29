"""fx watch

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-24 00:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('fx_watch',
    sa.Column('base', sa.String(length=8), nullable=False),
    sa.Column('quote', sa.String(length=8), nullable=False),
    sa.Column('added_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('base', 'quote')
    )


def downgrade() -> None:
    op.drop_table('fx_watch')
