"""Add department column to candidates

Revision ID: f9d2a7e4b102
Revises: a5c8f2b1d34e
Create Date: 2026-12-17 08:40:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = 'f9d2a7e4b102'
down_revision = 'a5c8f2b1d34e'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = inspect(bind)
    cols = {c['name'] for c in insp.get_columns('candidates')}
    if 'department' not in cols:
        op.add_column('candidates', sa.Column('department', sa.String(length=120), nullable=True))


def downgrade():
    bind = op.get_bind()
    insp = inspect(bind)
    cols = {c['name'] for c in insp.get_columns('candidates')}
    if 'department' in cols:
        op.drop_column('candidates', 'department')
