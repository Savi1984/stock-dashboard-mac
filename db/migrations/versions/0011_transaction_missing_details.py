"""transaction missing details

Trades can be recorded before every detail is known (date, price, fees). The fields still to
be filled in are listed here, comma-separated (e.g. "date,fees"); NULL = complete.

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-25 00:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('transactions') as batch:
        batch.add_column(sa.Column('missing_details', sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('transactions') as batch:
        batch.drop_column('missing_details')
