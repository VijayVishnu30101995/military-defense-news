"""News retention: run log, and an index on articles.published_at

The nightly cleanup deletes stories published before a cutoff, in batches; the index
lets each batch find its rows without scanning the whole table. It also serves the
dashboard's date filters, which match on the same column.

Revision ID: a7c3e5f9b2d4
Revises: f1c7a3e9b5d2
Create Date: 2026-12-10 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c3e5f9b2d4'
down_revision: Union[str, Sequence[str], None] = 'f1c7a3e9b5d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index('ix_articles_published_at', 'articles', ['published_at'])
    op.create_table(
        'retention_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('trigger', sa.String(length=20), nullable=False, server_default='schedule'),
        sa.Column('retention_days', sa.Integer(), nullable=True),
        sa.Column('cutoff', sa.DateTime(timezone=True), nullable=True),
        sa.Column('deleted_articles', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('batches', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('message', sa.Text(), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('duration_ms', sa.Integer(), nullable=True),
    )
    op.create_index('ix_retention_runs_started_at', 'retention_runs', ['started_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_retention_runs_started_at', table_name='retention_runs')
    op.drop_table('retention_runs')
    op.drop_index('ix_articles_published_at', table_name='articles')
