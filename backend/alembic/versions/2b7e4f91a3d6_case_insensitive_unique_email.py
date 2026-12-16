"""case-insensitive unique email

Replaces the plain case-sensitive UNIQUE index on users.email with a
UNIQUE index on lower(email), so two emails differing only by letter
case (e.g. dhayes@DeltaHealthCenter.org vs dhayes@deltahealthcenter.org)
can no longer both exist. Every lookup in the app already matches
email case-insensitively (login_with_entra, entra_sync, the MCP
server's lookup_employee_id_by_email) - the DB just wasn't enforcing
the same rule, which is exactly how the Davis Hayes / Davis Hayes Jr
duplicate got created and silently misdirected ticket assignment.

A plain (non-unique) index on email is kept, matching the name the
ORM's Column(..., index=True) expects, so directory queries that order
by email (GET /users/directory) aren't left scanning the whole table.

Revision ID: 2b7e4f91a3d6
Revises: 5f3a9c1d2e7b
Create Date: 2026-12-16 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '2b7e4f91a3d6'
down_revision: Union[str, Sequence[str], None] = '5f3a9c1d2e7b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # The existing case-sensitive uniqueness on email has drifted across
    # environments (a named UNIQUE CONSTRAINT backed by index
    # uq_users_email locally, a plain UNIQUE INDEX named ix_users_email on
    # UAT - a pre-existing inconsistency, not introduced here) - drop
    # whichever form exists so this migration applies cleanly either way.
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS uq_users_email")
    op.execute("DROP INDEX IF EXISTS uq_users_email")
    op.execute("DROP INDEX IF EXISTS ix_users_email")
    op.create_index('ix_users_email', 'users', ['email'], unique=False)
    op.execute("CREATE UNIQUE INDEX ix_users_email_lower ON users (lower(email))")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP INDEX ix_users_email_lower")
    op.drop_index('ix_users_email', table_name='users')
    op.create_index('ix_users_email', 'users', ['email'], unique=True)
