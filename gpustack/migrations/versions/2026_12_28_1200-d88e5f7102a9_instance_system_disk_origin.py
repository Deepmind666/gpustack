"""Record the initial launch only for instances with a persistent system disk."""

from alembic import op
import sqlalchemy as sa

from gpustack.migrations.utils import column_exists, table_exists

revision = 'd88e5f7102a9'
down_revision = 'bd310daa1874'
branch_labels = None
depends_on = None

_TABLE = 'gpu_instances'
_COLUMN = 'system_disk_origin'


def upgrade() -> None:
    if table_exists(_TABLE) and not column_exists(_TABLE, _COLUMN):
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(32), nullable=True))


def downgrade() -> None:
    if table_exists(_TABLE) and column_exists(_TABLE, _COLUMN):
        table = sa.table(_TABLE, sa.column(_COLUMN, sa.String(32)))
        disks = sa.select(table.c.system_disk_origin).where(
            table.c.system_disk_origin.is_not(None)
        ).limit(1)
        if op.get_bind().execute(disks).first() is not None:
            raise RuntimeError('Persistent system disks still depend on this schema')
        op.drop_column(_TABLE, _COLUMN)
