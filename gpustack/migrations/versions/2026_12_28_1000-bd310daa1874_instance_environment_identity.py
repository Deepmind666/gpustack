"""Assign stable private environment and per-launch identifiers to instances."""

from uuid import uuid4

from alembic import op
import sqlalchemy as sa

from gpustack.migrations.utils import column_exists, index_exists

revision = 'bd310daa1874'
down_revision = '7db18c6f235a'
branch_labels = None
depends_on = None

_TABLE = 'gpu_instances'
_COLUMNS = ('environment_id', 'run_id')


def _has_index(name):
    conn = op.get_bind()
    if conn.dialect.name == 'mysql':
        return conn.execute(sa.text(
            "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = :table AND INDEX_NAME = :name"
        ), {"table": _TABLE, "name": name}).first() is not None
    return index_exists(_TABLE, name)


def upgrade() -> None:
    conn = op.get_bind()
    for name in _COLUMNS:
        if not column_exists(_TABLE, name):
            op.add_column(_TABLE, sa.Column(name, sa.String(32), nullable=True))
        table = sa.table(_TABLE, sa.column('id', sa.Integer), sa.column(name, sa.String(32)))
        # A partial upgrade may have already assigned some IDs. Never replace one.
        column = table.c[name]
        missing = sa.select(table.c.id).where(column.is_(None)).order_by(table.c.id).limit(500)
        while ids := conn.execute(missing).scalars().all():
            conn.execute(
                table.update().where(table.c.id == sa.bindparam('row_id'), column.is_(None))
                .values({name: sa.bindparam('identity')}),
                [{'row_id': i, 'identity': uuid4().hex} for i in ids],
            )
        if any(c['name'] == name and c['nullable'] for c in sa.inspect(conn).get_columns(_TABLE)):
            with op.batch_alter_table(_TABLE) as batch:
                batch.alter_column(name, existing_type=sa.String(32), nullable=False)
        index = f'ix_{_TABLE}_{name}'
        if not _has_index(index):
            op.create_index(index, _TABLE, [name], unique=True)


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        index = f'ix_{_TABLE}_{name}'
        if _has_index(index):
            op.drop_index(index, table_name=_TABLE)
        if column_exists(_TABLE, name):
            op.drop_column(_TABLE, name)
