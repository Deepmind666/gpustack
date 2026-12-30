"""Persist deactivation cutoffs for databases with existing principals."""

from alembic import op
import sqlalchemy as sa

from gpustack.migrations.utils import column_exists, table_exists

revision = '9320a8c533c1'
down_revision = '7db18c6f235a'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if table_exists('principals') and not column_exists('principals', 'sessions_revoked_us'):
        op.add_column('principals', sa.Column('sessions_revoked_us', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    if table_exists('principals') and column_exists('principals', 'sessions_revoked_us'):
        op.drop_column('principals', 'sessions_revoked_us')
