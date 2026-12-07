"""add part statuses and SLA pause

Adds the ticket statuses awaiting_part ("Awaiting part on order") and
part_on_hand ("Part on-hand"), and the columns that pause the SLA clock
while a ticket waits on a part.

Revision ID: 5f3a9c1d2e7b
Revises: 09e04f6e7cd7
Create Date: 2026-12-07 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5f3a9c1d2e7b'
down_revision: Union[str, Sequence[str], None] = '09e04f6e7cd7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE can't share a transaction with code that uses
    # the new value, so it runs in its own autocommit block. IF NOT EXISTS
    # makes a re-run after a partial failure safe. SQLAlchemy stores the enum
    # member names, which match the values here.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE ticketstatus ADD VALUE IF NOT EXISTS 'awaiting_part' AFTER 'in_progress'")
        op.execute("ALTER TYPE ticketstatus ADD VALUE IF NOT EXISTS 'part_on_hand' AFTER 'awaiting_part'")

    op.add_column('tickets', sa.Column('sla_paused_at', sa.DateTime(), nullable=True))
    op.add_column('tickets', sa.Column('sla_paused_seconds', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('tickets', 'sla_paused_seconds')
    op.drop_column('tickets', 'sla_paused_at')
    # Postgres can't drop enum values. Move any tickets using them back to
    # in_progress so they stay valid; the unused values remain in the type.
    op.execute("UPDATE tickets SET status = 'in_progress' WHERE status IN ('awaiting_part', 'part_on_hand')")
