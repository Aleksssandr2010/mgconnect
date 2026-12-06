"""focus mode columns on users

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-03 23:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('focus_until', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('focus_label', sa.String(length=40), nullable=True))
        b.add_column(sa.Column('focus_schedule', sa.Text(), nullable=True))
        b.add_column(sa.Column('focus_tz', sa.String(length=64), nullable=True, server_default='Europe/Moscow'))
        b.add_column(sa.Column('focus_visible', sa.Boolean(), nullable=True, server_default=sa.true()))
        b.add_column(sa.Column('focus_urgent', sa.Boolean(), nullable=True, server_default=sa.true()))


def downgrade():
    with op.batch_alter_table('users') as b:
        for c in ('focus_urgent', 'focus_visible', 'focus_tz', 'focus_schedule', 'focus_label', 'focus_until'):
            b.drop_column(c)
