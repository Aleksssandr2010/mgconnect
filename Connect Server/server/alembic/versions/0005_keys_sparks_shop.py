"""Connect 1.4: sign-in with a key file, «Искры» ledger, «Лавка» items, promo codes with sparks

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-05 15:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

BigId = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('sparks', sa.Integer(), server_default='0', nullable=False))
        b.add_column(sa.Column('deco', sa.String(length=24), nullable=True))
        b.add_column(sa.Column('nameplate', sa.String(length=24), nullable=True))
        b.add_column(sa.Column('profile_fx', sa.String(length=24), nullable=True))
        b.add_column(sa.Column('streak', sa.Integer(), server_default='0', nullable=False))
        b.add_column(sa.Column('streak_day', sa.String(length=10), nullable=True))
    with op.batch_alter_table('promo_codes') as b:
        b.add_column(sa.Column('sparks', sa.Integer(), server_default='0', nullable=False))
    op.create_table('login_keys',
                    sa.Column('id', sa.String(length=24), nullable=False),
                    sa.Column('user_id', sa.String(length=36), nullable=False),
                    sa.Column('verifier', sa.String(length=64), nullable=False),
                    sa.Column('name', sa.String(length=64), nullable=False),
                    sa.Column('created_by', sa.String(length=36), nullable=True),
                    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
                    sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
                    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
                    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
                    sa.Column('one_time', sa.Boolean(), server_default='0', nullable=False),
                    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
                    sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_login_keys_user_id', 'login_keys', ['user_id'], unique=False)
    op.create_table('spark_ledger',
                    sa.Column('id', BigId, autoincrement=True, nullable=False),
                    sa.Column('user_id', sa.String(length=36), nullable=False),
                    sa.Column('delta', sa.Integer(), nullable=False),
                    sa.Column('reason', sa.String(length=16), nullable=False),
                    sa.Column('ref', sa.String(length=80), nullable=False),
                    sa.Column('note', sa.String(length=100), nullable=False),
                    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
                    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('user_id', 'reason', 'ref'))
    op.create_index('ix_spark_ledger_user_id', 'spark_ledger', ['user_id'], unique=False)
    op.create_table('user_items',
                    sa.Column('user_id', sa.String(length=36), nullable=False),
                    sa.Column('item_id', sa.String(length=24), nullable=False),
                    sa.Column('source', sa.String(length=12), nullable=False),
                    sa.Column('from_user_id', sa.String(length=36), nullable=True),
                    sa.Column('acquired_at', sa.DateTime(timezone=True), nullable=False),
                    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
                    sa.PrimaryKeyConstraint('user_id', 'item_id'))


def downgrade():
    op.drop_table('user_items')
    op.drop_index('ix_spark_ledger_user_id', table_name='spark_ledger')
    op.drop_table('spark_ledger')
    op.drop_index('ix_login_keys_user_id', table_name='login_keys')
    op.drop_table('login_keys')
    with op.batch_alter_table('promo_codes') as b:
        b.drop_column('sparks')
    with op.batch_alter_table('users') as b:
        for c in ('streak_day', 'streak', 'profile_fx', 'nameplate', 'deco', 'sparks'):
            b.drop_column(c)
