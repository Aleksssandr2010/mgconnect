"""Connect 1.2: payments, promo codes, grant revocation, profile card fields, account deletion

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-04 03:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

BigId = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('profile_color', sa.String(length=16), nullable=True))
        b.add_column(sa.Column('status_emoji', sa.String(length=32), nullable=True))
        b.add_column(sa.Column('status_text', sa.String(length=40), nullable=True))
        b.add_column(sa.Column('status_until', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('avatar_frame', sa.String(length=16), nullable=True))
        b.add_column(sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table('plus_grants') as b:
        b.add_column(sa.Column('payment_id', sa.String(length=36), nullable=True))
        b.add_column(sa.Column('from_user_id', sa.String(length=36), nullable=True))
        b.add_column(sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True))
        b.create_index('ix_plus_grants_payment_id', ['payment_id'], unique=False)
    op.create_table('payments',
                    sa.Column('id', sa.String(length=36), nullable=False),
                    sa.Column('user_id', sa.String(length=36), nullable=False),
                    sa.Column('recipient_id', sa.String(length=36), nullable=False),
                    sa.Column('client_key', sa.String(length=64), nullable=False),
                    sa.Column('plan', sa.String(length=8), nullable=False),
                    sa.Column('days', sa.Integer(), nullable=False),
                    sa.Column('amount', sa.Integer(), nullable=False),
                    sa.Column('currency', sa.String(length=3), nullable=False),
                    sa.Column('provider', sa.String(length=12), nullable=False),
                    sa.Column('provider_payment_id', sa.String(length=64), nullable=True),
                    sa.Column('status', sa.String(length=12), nullable=False),
                    sa.Column('confirmation_url', sa.String(length=600), nullable=False),
                    sa.Column('secret_hash', sa.String(length=64), nullable=True),
                    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
                    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
                    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
                    sa.Column('refunded_at', sa.DateTime(timezone=True), nullable=True),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('provider_payment_id'),
                    sa.UniqueConstraint('user_id', 'client_key'))
    op.create_index('ix_payments_user_id', 'payments', ['user_id'], unique=False)
    op.create_table('promo_codes',
                    sa.Column('id', BigId, autoincrement=True, nullable=False),
                    sa.Column('code', sa.String(length=32), nullable=False),
                    sa.Column('days', sa.Integer(), nullable=False),
                    sa.Column('max_uses', sa.Integer(), nullable=True),
                    sa.Column('uses', sa.Integer(), nullable=False),
                    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
                    sa.Column('note', sa.String(length=100), nullable=False),
                    sa.Column('created_by', sa.String(length=36), nullable=True),
                    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
                    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('code'))
    op.create_table('promo_redemptions',
                    sa.Column('promo_id', BigId, nullable=False),
                    sa.Column('user_id', sa.String(length=36), nullable=False),
                    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
                    sa.ForeignKeyConstraint(['promo_id'], ['promo_codes.id'], ondelete='CASCADE'),
                    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
                    sa.PrimaryKeyConstraint('promo_id', 'user_id'))


def downgrade():
    op.drop_table('promo_redemptions')
    op.drop_table('promo_codes')
    op.drop_index('ix_payments_user_id', table_name='payments')
    op.drop_table('payments')
    with op.batch_alter_table('plus_grants') as b:
        b.drop_index('ix_plus_grants_payment_id')
        for c in ('revoked_at', 'from_user_id', 'payment_id'):
            b.drop_column(c)
    with op.batch_alter_table('users') as b:
        for c in ('deleted_at', 'avatar_frame', 'status_until', 'status_text', 'status_emoji', 'profile_color'):
            b.drop_column(c)
