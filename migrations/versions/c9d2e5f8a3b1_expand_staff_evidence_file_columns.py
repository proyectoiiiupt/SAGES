"""Expand StaffEvidence file_name and file_path to VARCHAR(255)

Revision ID: c9d2e5f8a3b1
Revises: a1c4d8e9b2f5
Create Date: 2026-11-30 23:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c9d2e5f8a3b1'
down_revision = 'a1c4d8e9b2f5'
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        'staff_evidences',
        'file_name',
        existing_type=sa.String(length=100),
        type_=sa.String(length=255),
        existing_nullable=False,
        schema='sages'
    )
    op.alter_column(
        'staff_evidences',
        'file_path',
        existing_type=sa.String(length=100),
        type_=sa.String(length=255),
        existing_nullable=False,
        schema='sages'
    )


def downgrade():
    op.alter_column(
        'staff_evidences',
        'file_path',
        existing_type=sa.String(length=255),
        type_=sa.String(length=100),
        existing_nullable=False,
        schema='sages'
    )
    op.alter_column(
        'staff_evidences',
        'file_name',
        existing_type=sa.String(length=255),
        type_=sa.String(length=100),
        existing_nullable=False,
        schema='sages'
    )
