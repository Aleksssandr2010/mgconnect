"""database blob backend (BLOB_BACKEND=db)

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-03 21:30:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('blob_data',
                    sa.Column('upload_id', sa.String(length=36), nullable=False),
                    sa.Column('idx', sa.Integer(), nullable=False),
                    sa.Column('data', sa.LargeBinary(), nullable=False),
                    sa.PrimaryKeyConstraint('upload_id', 'idx'))


def downgrade():
    op.drop_table('blob_data')
